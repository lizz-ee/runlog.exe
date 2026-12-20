use std::collections::VecDeque;
use std::fs::{self, File};
use std::path::Path;
use std::slice;
use std::sync::atomic::{self, AtomicBool};
use std::sync::{Arc, mpsc};
use std::thread::{self, JoinHandle};

use parking_lot::{Condvar, Mutex};
use windows::Foundation::{TimeSpan, TypedEventHandler};
use windows::Graphics::DirectX::Direct3D11::IDirect3DSurface;
use windows::Graphics::Imaging::{BitmapAlphaMode, BitmapEncoder, BitmapPixelFormat};
use windows::Media::Core::{
    AudioStreamDescriptor, MediaStreamSample, MediaStreamSource,
    MediaStreamSourceSampleRequestedEventArgs, MediaStreamSourceStartingEventArgs,
    VideoStreamDescriptor,
};
use windows::Media::MediaProperties::{
    AudioEncodingProperties, ContainerEncodingProperties, MediaEncodingProfile,
    MediaEncodingSubtypes, VideoEncodingProperties,
};
use windows::Media::Transcoding::MediaTranscoder;
use windows::Security::Cryptography::CryptographicBuffer;
use windows::Storage::Streams::{
    Buffer, DataReader, IRandomAccessStream, InMemoryRandomAccessStream, InputStreamOptions,
};
use windows::Storage::{FileAccessMode, StorageFile};
use windows::System::Threading::{ThreadPool, WorkItemHandler, WorkItemOptions, WorkItemPriority};
use windows::core::{HSTRING, Interface};

use crate::d3d11::SendDirectX;
use crate::frame::{Frame, ImageFormat};
use crate::settings::ColorFormat;

#[derive(thiserror::Error, Eq, PartialEq, Clone, Debug)]
pub enum ImageEncoderError {
    #[error("This color format is not supported for saving as an image")]
    UnsupportedFormat,
    #[error("Windows API error: {0}")]
    WindowsError(#[from] windows::core::Error),
}

/// The `ImageEncoder` struct is used to encode image buffers into image bytes with a specified format and color format.
pub struct ImageEncoder {
    format: ImageFormat,
    color_format: ColorFormat,
}

impl ImageEncoder {
    /// Creates a new `ImageEncoder` with the specified format and color format.
    ///
    /// # Arguments
    ///
    /// * `format` - The desired image format.
    /// * `color_format` - The desired color format.
    ///
    /// # Returns
    ///
    /// A new `ImageEncoder` instance.
    #[must_use]
    #[inline]
    pub const fn new(format: ImageFormat, color_format: ColorFormat) -> Self {
        Self { format, color_format }
    }

    /// Encodes the image buffer into image bytes with the specified format.
    ///
    /// # Arguments
    ///
    /// * `image_buffer` - The image buffer to encode.
    /// * `width` - The width of the image.
    /// * `height` - The height of the image.
    ///
    /// # Returns
    ///
    /// The encoded image bytes as a `Vec<u8>`.
    ///
    /// # Errors
    ///
    /// Returns an `ImageEncoderError` if the encoding fails or if the color format is unsupported.
    #[inline]
    pub fn encode(
        &self,
        image_buffer: &[u8],
        width: u32,
        height: u32,
    ) -> Result<Vec<u8>, ImageEncoderError> {
        let encoder = match self.format {
            ImageFormat::Jpeg => BitmapEncoder::JpegEncoderId()?,
            ImageFormat::Png => BitmapEncoder::PngEncoderId()?,
            ImageFormat::Gif => BitmapEncoder::GifEncoderId()?,
            ImageFormat::Tiff => BitmapEncoder::TiffEncoderId()?,
            ImageFormat::Bmp => BitmapEncoder::BmpEncoderId()?,
            ImageFormat::JpegXr => BitmapEncoder::JpegXREncoderId()?,
        };

        let stream = InMemoryRandomAccessStream::new()?;
        let encoder = BitmapEncoder::CreateAsync(encoder, &stream)?.get()?;

        let pixelformat = match self.color_format {
            ColorFormat::Bgra8 => BitmapPixelFormat::Bgra8,
            ColorFormat::Rgba8 => BitmapPixelFormat::Rgba8,
            ColorFormat::Rgba16F => return Err(ImageEncoderError::UnsupportedFormat),
        };

        encoder.SetPixelData(
            pixelformat,
            BitmapAlphaMode::Premultiplied,
            width,
            height,
            1.0,
            1.0,
            image_buffer,
        )?;

        encoder.FlushAsync()?.get()?;

        let buffer = Buffer::Create(u32::try_from(stream.Size()?).unwrap())?;
        stream.ReadAsync(&buffer, buffer.Capacity()?, InputStreamOptions::None)?.get()?;

        let data_reader = DataReader::FromBuffer(&buffer)?;
        let length = data_reader.UnconsumedBufferLength()?;
        let mut bytes = vec![0u8; length as usize];
        data_reader.ReadBytes(&mut bytes)?;

        Ok(bytes)
    }
}

#[derive(thiserror::Error, Debug)]
pub enum VideoEncoderError {
    #[error("Windows API error: {0}")]
    WindowsError(#[from] windows::core::Error),
    #[error("Failed to send frame: {0}")]
    FrameSendError(#[from] mpsc::SendError<Option<(VideoEncoderSource, TimeSpan)>>),
    #[error("Failed to send audio: {0}")]
    AudioSendError(#[from] mpsc::SendError<Option<(AudioEncoderSource, TimeSpan)>>),
    #[error("Video encoding is disabled")]
    VideoDisabled,
    #[error("Audio encoding is disabled")]
    AudioDisabled,
    #[error("I/O error: {0}")]
    IoError(#[from] std::io::Error),
    #[error("Failed to snapshot a WGC frame for the encoder: {0}")]
    FrameSnapshotError(#[from] crate::frame::Error),
    #[error("Encoder snapshot queue is full")]
    FrameBackpressure,
    #[error("Native encoder failed: {0}")]
    NativeEncodingError(String),
}

unsafe impl Send for VideoEncoderError {}
unsafe impl Sync for VideoEncoderError {}

/// The `VideoEncoderSource` enum represents all the types that can be sent to the encoder.
type SnapshotRelease = Arc<(Mutex<VecDeque<usize>>, Condvar)>;
type VideoFrameReceiver =
    Arc<Mutex<mpsc::Receiver<Option<(VideoEncoderSource, TimeSpan)>>>>;
type AudioFrameReceiver =
    Arc<Mutex<mpsc::Receiver<Option<(AudioEncoderSource, TimeSpan)>>>>;

pub enum VideoEncoderSource {
    DirectX { surface: SendDirectX<IDirect3DSurface>, slot: usize, release: SnapshotRelease },
    Buffer((SendDirectX<*const u8>, usize)),
}

/// The `AudioEncoderSource` enum represents all the types that can be sent to the encoder.
pub enum AudioEncoderSource {
    Buffer((SendDirectX<*const u8>, usize)),
}

/// The `VideoSettingsBuilder` struct is used to configure settings for the video encoder.
pub struct VideoSettingsBuilder {
    sub_type: VideoSettingsSubType,
    bitrate: u32,
    width: u32,
    height: u32,
    input_width: u32,
    input_height: u32,
    frame_rate: u32,
    pixel_aspect_ratio: (u32, u32),
    disabled: bool,
}

impl VideoSettingsBuilder {
    pub const fn new(width: u32, height: u32) -> Self {
        Self {
            bitrate: 15000000,
            frame_rate: 60,
            pixel_aspect_ratio: (1, 1),
            sub_type: VideoSettingsSubType::HEVC,
            width,
            height,
            input_width: width,
            input_height: height,
            disabled: false,
        }
    }

    pub const fn sub_type(mut self, sub_type: VideoSettingsSubType) -> Self {
        self.sub_type = sub_type;
        self
    }

    pub const fn bitrate(mut self, bitrate: u32) -> Self {
        self.bitrate = bitrate;
        self
    }

    pub const fn width(mut self, width: u32) -> Self {
        self.width = width;
        self
    }

    pub const fn height(mut self, height: u32) -> Self {
        self.height = height;
        self
    }

    /// Describe the incoming frame independently from the encoded output.
    /// Media Transcoder can then scale the full Direct3D surface.
    pub const fn input_size(mut self, width: u32, height: u32) -> Self {
        self.input_width = width;
        self.input_height = height;
        self
    }

    pub const fn frame_rate(mut self, frame_rate: u32) -> Self {
        self.frame_rate = frame_rate;
        self
    }

    pub const fn pixel_aspect_ratio(mut self, pixel_aspect_ratio: (u32, u32)) -> Self {
        self.pixel_aspect_ratio = pixel_aspect_ratio;
        self
    }

    pub const fn disabled(mut self, disabled: bool) -> Self {
        self.disabled = disabled;
        self
    }

    fn build(self) -> Result<(VideoEncodingProperties, bool, (u32, u32)), VideoEncoderError> {
        let properties = VideoEncodingProperties::new()?;

        properties.SetSubtype(&self.sub_type.to_hstring())?;
        properties.SetBitrate(self.bitrate)?;
        properties.SetWidth(self.width)?;
        properties.SetHeight(self.height)?;
        properties.FrameRate()?.SetNumerator(self.frame_rate)?;
        properties.FrameRate()?.SetDenominator(1)?;
        properties.PixelAspectRatio()?.SetNumerator(self.pixel_aspect_ratio.0)?;
        properties.PixelAspectRatio()?.SetDenominator(self.pixel_aspect_ratio.1)?;

        Ok((properties, self.disabled, (self.input_width, self.input_height)))
    }
}

/// The `AudioSettingsBuilder` is used to configure settings for the audio encoder.
pub struct AudioSettingsBuilder {
    bitrate: u32,
    channel_count: u32,
    sample_rate: u32,
    bit_per_sample: u32,
    sub_type: AudioSettingsSubType,
    disabled: bool,
}

impl AudioSettingsBuilder {
    pub const fn new() -> Self {
        Self {
            bitrate: 192000,
            channel_count: 2,
            sample_rate: 48000,
            bit_per_sample: 16,
            sub_type: AudioSettingsSubType::AAC,
            disabled: false,
        }
    }
    pub const fn bitrate(mut self, bitrate: u32) -> Self {
        self.bitrate = bitrate;
        self
    }

    pub const fn channel_count(mut self, channel_count: u32) -> Self {
        self.channel_count = channel_count;
        self
    }

    pub const fn sample_rate(mut self, sample_rate: u32) -> Self {
        self.sample_rate = sample_rate;
        self
    }

    pub const fn bit_per_sample(mut self, bit_per_sample: u32) -> Self {
        self.bit_per_sample = bit_per_sample;
        self
    }

    pub const fn sub_type(mut self, sub_type: AudioSettingsSubType) -> Self {
        self.sub_type = sub_type;
        self
    }

    pub const fn disabled(mut self, disabled: bool) -> Self {
        self.disabled = disabled;
        self
    }

    fn build(self) -> Result<(AudioEncodingProperties, bool), VideoEncoderError> {
        let properties = AudioEncodingProperties::new()?;
        properties.SetBitrate(self.bitrate)?;
        properties.SetChannelCount(self.channel_count)?;
        properties.SetSampleRate(self.sample_rate)?;
        properties.SetBitsPerSample(self.bit_per_sample)?;
        properties.SetSubtype(&self.sub_type.to_hstring())?;

        Ok((properties, self.disabled))
    }
}

impl Default for AudioSettingsBuilder {
    fn default() -> Self {
        Self::new()
    }
}

/// The `ContainerSettingsBuilder` is used to configure settings for the container.
pub struct ContainerSettingsBuilder {
    sub_type: ContainerSettingsSubType,
}

impl ContainerSettingsBuilder {
    pub const fn new() -> Self {
        Self { sub_type: ContainerSettingsSubType::MPEG4 }
    }

    pub const fn sub_type(mut self, sub_type: ContainerSettingsSubType) -> Self {
        self.sub_type = sub_type;
        self
    }

    fn build(self) -> Result<ContainerEncodingProperties, VideoEncoderError> {
        let properties = ContainerEncodingProperties::new()?;
        properties.SetSubtype(&self.sub_type.to_hstring())?;
        Ok(properties)
    }
}

impl Default for ContainerSettingsBuilder {
    fn default() -> Self {
        Self::new()
    }
}

/// The `VideoSettingsSubType` enum represents the subtypes for the video encoder.
#[derive(Eq, PartialEq, Clone, Copy, Debug)]
pub enum VideoSettingsSubType {
    ARGB32,
    BGRA8,
    D16,
    H263,
    H264,
    H264ES,
    HEVC,
    HEVCES,
    IYUV,
    L8,
    L16,
    MJPG,
    NV12,
    MPEG1,
    MPEG2,
    RGB24,
    RGB32,
    WMV3,
    WVC1,
    VP9,
    YUY2,
    YV12,
}

impl VideoSettingsSubType {
    pub fn to_hstring(&self) -> HSTRING {
        let s = match self {
            Self::ARGB32 => "ARGB32",
            Self::BGRA8 => "BGRA8",
            Self::D16 => "D16",
            Self::H263 => "H263",
            Self::H264 => "H264",
            Self::H264ES => "H264ES",
            Self::HEVC => "HEVC",
            Self::HEVCES => "HEVCES",
            Self::IYUV => "IYUV",
            Self::L8 => "L8",
            Self::L16 => "L16",
            Self::MJPG => "MJPG",
            Self::NV12 => "NV12",
            Self::MPEG1 => "MPEG1",
            Self::MPEG2 => "MPEG2",
            Self::RGB24 => "RGB24",
            Self::RGB32 => "RGB32",
            Self::WMV3 => "WMV3",
            Self::WVC1 => "WVC1",
            Self::VP9 => "VP9",
            Self::YUY2 => "YUY2",
            Self::YV12 => "YV12",
        };

        HSTRING::from(s)
    }
}

/// The `AudioSettingsSubType` enum represents the subtypes for the audio encoder.
#[derive(Eq, PartialEq, Clone, Copy, Debug)]
pub enum AudioSettingsSubType {
    AAC,
    AC3,
    AACADTS,
    AACHDCP,
    AC3SPDIF,
    AC3HDCP,
    ADTS,
    ALAC,
    AMRNB,
    AWRWB,
    DTS,
    EAC3,
    FLAC,
    Float,
    MP3,
    MPEG,
    OPUS,
    PCM,
    WMA8,
    WMA9,
    Vorbis,
}

impl AudioSettingsSubType {
    pub fn to_hstring(&self) -> HSTRING {
        let s = match self {
            Self::AAC => "AAC",
            Self::AC3 => "AC3",
            Self::AACADTS => "AACADTS",
            Self::AACHDCP => "AACHDCP",
            Self::AC3SPDIF => "AC3SPDIF",
            Self::AC3HDCP => "AC3HDCP",
            Self::ADTS => "ADTS",
            Self::ALAC => "ALAC",
            Self::AMRNB => "AMRNB",
            Self::AWRWB => "AWRWB",
            Self::DTS => "DTS",
            Self::EAC3 => "EAC3",
            Self::FLAC => "FLAC",
            Self::Float => "Float",
            Self::MP3 => "MP3",
            Self::MPEG => "MPEG",
            Self::OPUS => "OPUS",
            Self::PCM => "PCM",
            Self::WMA8 => "WMA8",
            Self::WMA9 => "WMA9",
            Self::Vorbis => "Vorbis",
        };

        HSTRING::from(s)
    }
}

/// The `ContainerSettingsSubType` enum represents the subtypes for the container.
#[derive(Eq, PartialEq, Clone, Copy, Debug)]
pub enum ContainerSettingsSubType {
    ASF,
    MP3,
    MPEG4,
    AVI,
    MPEG2,
    WAVE,
    AACADTS,
    ADTS,
    GP3,
    AMR,
    FLAC,
}

impl ContainerSettingsSubType {
    pub fn to_hstring(&self) -> HSTRING {
        match self {
            Self::ASF => HSTRING::from("ASF"),
            Self::MP3 => HSTRING::from("MP3"),
            Self::MPEG4 => HSTRING::from("MPEG4"),
            Self::AVI => HSTRING::from("AVI"),
            Self::MPEG2 => HSTRING::from("MPEG2"),
            Self::WAVE => HSTRING::from("WAVE"),
            Self::AACADTS => HSTRING::from("AACADTS"),
            Self::ADTS => HSTRING::from("ADTS"),
            Self::GP3 => HSTRING::from("3GP"),
            Self::AMR => HSTRING::from("AMR"),
            Self::FLAC => HSTRING::from("FLAC"),
        }
    }
}

/// The `VideoEncoder` struct is used to encode video frames and save them to a specified file path.
struct WinRtVideoEncoder {
    first_timestamp: Option<TimeSpan>,
    frame_sender: mpsc::Sender<Option<(VideoEncoderSource, TimeSpan)>>,
    audio_sender: mpsc::Sender<Option<(AudioEncoderSource, TimeSpan)>>,
    sample_requested: i64,
    media_stream_source: MediaStreamSource,
    starting: i64,
    transcode_thread: Option<JoinHandle<Result<(), VideoEncoderError>>>,
    frame_notify: Arc<(Mutex<bool>, Condvar)>,
    audio_notify: Arc<(Mutex<bool>, Condvar)>,
    error_notify: Arc<AtomicBool>,
    is_video_disabled: bool,
    is_audio_disabled: bool,
}

impl WinRtVideoEncoder {
    /// Feed Media Foundation from Windows' worker pool. `SampleRequested` is
    /// an event callback; blocking it on `Receiver::recv` can stall the whole
    /// media pipeline and, in turn, the WGC callback that submits frames.
    /// A deferral lets the event return immediately while a worker waits for
    /// the next GPU surface.
    fn attach_sample_requested_handler(
        media_stream_source: &MediaStreamSource,
        is_video_disabled: bool,
        is_audio_disabled: bool,
        frame_receiver: VideoFrameReceiver,
        audio_receiver: AudioFrameReceiver,
        frame_notify: Arc<(Mutex<bool>, Condvar)>,
        audio_notify: Arc<(Mutex<bool>, Condvar)>,
    ) -> Result<i64, VideoEncoderError> {
        let token = media_stream_source.SampleRequested(&TypedEventHandler::<
            MediaStreamSource,
            MediaStreamSourceSampleRequestedEventArgs,
        >::new(move |_, sample_requested| {
            let sample_requested = sample_requested.as_ref().expect(
                "MediaStreamSource SampleRequested parameter was None. This should not happen.",
            );
            let request = sample_requested.Request()?;
            let is_audio = request
                .StreamDescriptor()?
                .cast::<AudioStreamDescriptor>()
                .is_ok();
            let deferral = request.GetDeferral()?;

            if is_audio {
                if is_audio_disabled {
                    request.SetSample(None)?;
                    deferral.Complete()?;
                } else {
                    let request_clone = request;
                    let audio_receiver = audio_receiver.clone();
                    let audio_notify = audio_notify.clone();
                    ThreadPool::RunWithPriorityAndOptionsAsync(
                        &WorkItemHandler::new(move |_| {
                            match audio_receiver.lock().recv() {
                                Ok(Some((source, timestamp))) => {
                                    let sample = match source {
                                        AudioEncoderSource::Buffer(buffer_data) => {
                                            let buffer = buffer_data.0;
                                            let bytes = unsafe {
                                                slice::from_raw_parts(buffer.0, buffer_data.1)
                                            };
                                            let buffer =
                                                CryptographicBuffer::CreateFromByteArray(bytes)?;
                                            MediaStreamSample::CreateFromBuffer(
                                                &buffer, timestamp,
                                            )?
                                        }
                                    };
                                    request_clone.SetSample(&sample)?;
                                }
                                Ok(None) | Err(_) => request_clone.SetSample(None)?,
                            }
                            let (lock, cvar) = &*audio_notify;
                            *lock.lock() = true;
                            cvar.notify_one();
                            deferral.Complete()?;
                            Ok(())
                        }),
                        WorkItemPriority::Normal,
                        WorkItemOptions::None,
                    )?;
                }
            } else if is_video_disabled {
                request.SetSample(None)?;
                deferral.Complete()?;
            } else {
                let request_clone = request;
                let frame_receiver = frame_receiver.clone();
                let frame_notify = frame_notify.clone();
                ThreadPool::RunWithPriorityAndOptionsAsync(
                    &WorkItemHandler::new(move |_| {
                        match frame_receiver.lock().recv() {
                            Ok(Some((source, timestamp))) => {
                                let (sample, snapshot_to_release) = match source {
                                    VideoEncoderSource::DirectX {
                                        surface,
                                        slot,
                                        release,
                                    } => {
                                        let sample =
                                            MediaStreamSample::CreateFromDirect3D11Surface(
                                                &surface.0, timestamp,
                                            )?;
                                        (sample, Some((slot, release)))
                                    }
                                    VideoEncoderSource::Buffer(buffer_data) => {
                                        let buffer = buffer_data.0;
                                        let bytes = unsafe {
                                            slice::from_raw_parts(buffer.0, buffer_data.1)
                                        };
                                        let buffer =
                                            CryptographicBuffer::CreateFromByteArray(bytes)?;
                                        (
                                            MediaStreamSample::CreateFromBuffer(
                                                &buffer, timestamp,
                                            )?,
                                            None,
                                        )
                                    }
                                };
                                // SetSample transfers the sample to an asynchronous
                                // pipeline. Its return does not release the surface.
                                // Only Processed establishes the documented reuse
                                // boundary for a retained GPU texture.
                                if let Some((slot, release)) = snapshot_to_release {
                                    let returned = Arc::new(AtomicBool::new(false));
                                    let processed_returned = returned.clone();
                                    let processed_release = release.clone();
                                    sample.Processed(&TypedEventHandler::new(move |_, _| {
                                        if !processed_returned.swap(true, atomic::Ordering::AcqRel) {
                                            let (lock, cvar) = &*processed_release;
                                            lock.lock().push_back(slot);
                                            cvar.notify_one();
                                        }
                                        Ok(())
                                    }))?;
                                    if let Err(error) = request_clone.SetSample(&sample) {
                                        if !returned.swap(true, atomic::Ordering::AcqRel) {
                                            let (lock, cvar) = &*release;
                                            lock.lock().push_back(slot);
                                            cvar.notify_one();
                                        }
                                        return Err(error);
                                    }
                                } else {
                                    request_clone.SetSample(&sample)?;
                                }
                            }
                            Ok(None) | Err(_) => request_clone.SetSample(None)?,
                        }
                        let (lock, cvar) = &*frame_notify;
                        *lock.lock() = true;
                        cvar.notify_one();
                        deferral.Complete()?;
                        Ok(())
                    }),
                    WorkItemPriority::Normal,
                    WorkItemOptions::None,
                )?;
            }

            Ok(())
        }))?;

        Ok(token)
    }

    /// Creates a new `VideoEncoder` instance with the specified parameters.
    ///
    /// # Arguments
    ///
    /// * `encoder_type` - The type of video encoder to use.
    /// * `encoder_quality` - The quality of the video encoder.
    /// * `width` - The width of the video frames.
    /// * `height` - The height of the video frames.
    /// * `path` - The file path where the encoded video will be saved.
    ///
    /// # Returns
    ///
    /// Returns a `Result` containing the `VideoEncoder` instance if successful, or a
    /// `VideoEncoderError` if an error occurs.
    #[inline]
    pub fn new<P: AsRef<Path>>(
        video_settings: VideoSettingsBuilder,
        audio_settings: AudioSettingsBuilder,
        container_settings: ContainerSettingsBuilder,
        path: P,
    ) -> Result<Self, VideoEncoderError> {
        let path = path.as_ref();
        let media_encoding_profile = MediaEncodingProfile::new()?;

        let (video_encoding_properties, is_video_disabled, (input_width, input_height)) =
            video_settings.build()?;
        media_encoding_profile.SetVideo(&video_encoding_properties)?;
        let (audio_encoding_properties, is_audio_disabled) = audio_settings.build()?;
        media_encoding_profile.SetAudio(&audio_encoding_properties)?;
        let container_encoding_properties = container_settings.build()?;
        media_encoding_profile.SetContainer(&container_encoding_properties)?;

        let video_encoding_properties = VideoEncodingProperties::CreateUncompressed(
            &MediaEncodingSubtypes::Bgra8()?,
            input_width,
            input_height,
        )?;
        let video_stream_descriptor = VideoStreamDescriptor::Create(&video_encoding_properties)?;

        let audio_encoding_properties = AudioEncodingProperties::CreateAac(
            audio_encoding_properties.SampleRate()?,
            audio_encoding_properties.ChannelCount()?,
            audio_encoding_properties.Bitrate()?,
        )?;
        let audio_stream_descriptor = AudioStreamDescriptor::Create(&audio_encoding_properties)?;

        let media_stream_source = MediaStreamSource::CreateFromDescriptors(
            &video_stream_descriptor,
            &audio_stream_descriptor,
        )?;
        media_stream_source.SetBufferTime(TimeSpan::default())?;

        let starting = media_stream_source.Starting(&TypedEventHandler::<
            MediaStreamSource,
            MediaStreamSourceStartingEventArgs,
        >::new(move |_, stream_start| {
            let stream_start = stream_start
                .as_ref()
                .expect("MediaStreamSource Starting parameter was None. This should not happen.");

            stream_start.Request()?.SetActualStartPosition(TimeSpan { Duration: 0 })?;
            Ok(())
        }))?;

        let (frame_sender, frame_receiver) =
            mpsc::channel::<Option<(VideoEncoderSource, TimeSpan)>>();

        let (audio_sender, audio_receiver) =
            mpsc::channel::<Option<(AudioEncoderSource, TimeSpan)>>();

        let frame_notify = Arc::new((Mutex::new(false), Condvar::new()));
        let audio_notify = Arc::new((Mutex::new(false), Condvar::new()));

        let sample_requested = Self::attach_sample_requested_handler(
            &media_stream_source,
            is_video_disabled,
            is_audio_disabled,
            Arc::new(Mutex::new(frame_receiver)),
            Arc::new(Mutex::new(audio_receiver)),
            frame_notify.clone(),
            audio_notify.clone(),
        )?;

        let media_transcoder = MediaTranscoder::new()?;
        media_transcoder.SetHardwareAccelerationEnabled(true)?;

        File::create(path)?;
        let path = fs::canonicalize(path).unwrap().to_string_lossy()[4..].to_string();
        let path = Path::new(&path);

        let path = &HSTRING::from(path.as_os_str().to_os_string());

        let file = StorageFile::GetFileFromPathAsync(path)?.get()?;
        let media_stream_output = file.OpenAsync(FileAccessMode::ReadWrite)?.get()?;

        let transcode = media_transcoder
            .PrepareMediaStreamSourceTranscodeAsync(
                &media_stream_source,
                &media_stream_output,
                &media_encoding_profile,
            )?
            .get()?;

        let error_notify = Arc::new(AtomicBool::new(false));
        let transcode_thread = thread::spawn({
            let error_notify = error_notify.clone();
            let frame_notify = frame_notify.clone();
            let audio_notify = audio_notify.clone();

            move || -> Result<(), VideoEncoderError> {
                let result = transcode.TranscodeAsync().and_then(|operation| operation.get());
                if result.is_err() {
                    error_notify.store(true, atomic::Ordering::Release);
                    for notification in [&frame_notify, &audio_notify] {
                        let (lock, ready) = &**notification;
                        *lock.lock() = true;
                        ready.notify_all();
                    }
                }
                drop(media_transcoder);
                result.map_err(VideoEncoderError::from)
            }
        });

        Ok(Self {
            first_timestamp: None,
            frame_sender,
            audio_sender,
            sample_requested,
            media_stream_source,
            starting,
            transcode_thread: Some(transcode_thread),
            frame_notify,
            audio_notify,
            error_notify,
            is_video_disabled,
            is_audio_disabled,
        })
    }

    /// Creates a new `VideoEncoder` instance with the specified parameters.
    ///
    /// # Arguments
    ///
    /// * `encoder_type` - The type of video encoder to use.
    /// * `encoder_quality` - The quality of the video encoder.
    /// * `width` - The width of the video frames.
    /// * `height` - The height of the video frames.
    /// * `stream` - The stream where the encoded video will be saved.
    ///
    /// # Returns
    ///
    /// Returns a `Result` containing the `VideoEncoder` instance if successful, or a
    /// `VideoEncoderError` if an error occurs.
    #[inline]
    pub fn new_from_stream(
        video_settings: VideoSettingsBuilder,
        audio_settings: AudioSettingsBuilder,
        container_settings: ContainerSettingsBuilder,
        stream: IRandomAccessStream,
    ) -> Result<Self, VideoEncoderError> {
        let media_encoding_profile = MediaEncodingProfile::new()?;

        let (video_encoding_properties, is_video_disabled, (input_width, input_height)) =
            video_settings.build()?;
        media_encoding_profile.SetVideo(&video_encoding_properties)?;
        let (audio_encoding_properties, is_audio_disabled) = audio_settings.build()?;
        media_encoding_profile.SetAudio(&audio_encoding_properties)?;
        let container_encoding_properties = container_settings.build()?;
        media_encoding_profile.SetContainer(&container_encoding_properties)?;

        let video_encoding_properties = VideoEncodingProperties::CreateUncompressed(
            &MediaEncodingSubtypes::Bgra8()?,
            input_width,
            input_height,
        )?;
        let video_stream_descriptor = VideoStreamDescriptor::Create(&video_encoding_properties)?;

        let audio_encoding_properties = AudioEncodingProperties::CreateAac(
            audio_encoding_properties.SampleRate()?,
            audio_encoding_properties.ChannelCount()?,
            audio_encoding_properties.Bitrate()?,
        )?;
        let audio_stream_descriptor = AudioStreamDescriptor::Create(&audio_encoding_properties)?;

        let media_stream_source = MediaStreamSource::CreateFromDescriptors(
            &video_stream_descriptor,
            &audio_stream_descriptor,
        )?;
        media_stream_source.SetBufferTime(TimeSpan::default())?;

        let starting = media_stream_source.Starting(&TypedEventHandler::<
            MediaStreamSource,
            MediaStreamSourceStartingEventArgs,
        >::new(move |_, stream_start| {
            let stream_start = stream_start
                .as_ref()
                .expect("MediaStreamSource Starting parameter was None. This should not happen.");

            stream_start.Request()?.SetActualStartPosition(TimeSpan { Duration: 0 })?;
            Ok(())
        }))?;

        let (frame_sender, frame_receiver) =
            mpsc::channel::<Option<(VideoEncoderSource, TimeSpan)>>();

        let (audio_sender, audio_receiver) =
            mpsc::channel::<Option<(AudioEncoderSource, TimeSpan)>>();

        let frame_notify = Arc::new((Mutex::new(false), Condvar::new()));
        let audio_notify = Arc::new((Mutex::new(false), Condvar::new()));

        let sample_requested = Self::attach_sample_requested_handler(
            &media_stream_source,
            is_video_disabled,
            is_audio_disabled,
            Arc::new(Mutex::new(frame_receiver)),
            Arc::new(Mutex::new(audio_receiver)),
            frame_notify.clone(),
            audio_notify.clone(),
        )?;

        let media_transcoder = MediaTranscoder::new()?;
        media_transcoder.SetHardwareAccelerationEnabled(true)?;

        let transcode = media_transcoder
            .PrepareMediaStreamSourceTranscodeAsync(
                &media_stream_source,
                &stream,
                &media_encoding_profile,
            )?
            .get()?;

        let error_notify = Arc::new(AtomicBool::new(false));
        let transcode_thread = thread::spawn({
            let error_notify = error_notify.clone();
            let frame_notify = frame_notify.clone();
            let audio_notify = audio_notify.clone();

            move || -> Result<(), VideoEncoderError> {
                let result = transcode.TranscodeAsync().and_then(|operation| operation.get());
                if result.is_err() {
                    error_notify.store(true, atomic::Ordering::Release);
                    for notification in [&frame_notify, &audio_notify] {
                        let (lock, ready) = &**notification;
                        *lock.lock() = true;
                        ready.notify_all();
                    }
                }
                drop(media_transcoder);
                result.map_err(VideoEncoderError::from)
            }
        });

        Ok(Self {
            first_timestamp: None,
            frame_sender,
            audio_sender,
            sample_requested,
            media_stream_source,
            starting,
            transcode_thread: Some(transcode_thread),
            frame_notify,
            audio_notify,
            error_notify,
            is_video_disabled,
            is_audio_disabled,
        })
    }

    /// Sends a video frame to the video encoder for encoding.
    ///
    /// # Arguments
    ///
    /// * `frame` - A mutable reference to the `Frame` to be encoded.
    ///
    /// # Returns
    ///
    /// Returns `Ok(())` if the frame is successfully sent for encoding, or a `VideoEncoderError`
    /// if an error occurs.
    #[inline]
    pub fn send_frame(&mut self, frame: &mut Frame) -> Result<(), VideoEncoderError> {
        if self.is_video_disabled { return Err(VideoEncoderError::VideoDisabled); }
        let timestamp = frame.timestamp().Duration;
        let mut buffer = frame.buffer()?;
        // General WinRT stream/container modes use an owned byte buffer. Their
        // MediaTranscoder does not provide live GPU sample-release callbacks.
        self.send_frame_buffer(buffer.as_nopadding_buffer()?, timestamp)
    }

    /// Sends a video frame with audio to the video encoder for encoding.
    ///
    /// # Arguments
    ///
    /// * `frame` - A mutable reference to the `Frame` to be encoded.
    /// * `audio_buffer` - A reference to the audio byte slice to be encoded.
    ///
    /// # Returns
    ///
    /// Returns `Ok(())` if the frame is successfully sent for encoding, or a `VideoEncoderError`
    /// if an error occurs.
    #[inline]
    pub fn send_frame_with_audio(
        &mut self,
        frame: &mut Frame,
        audio_buffer: &[u8],
    ) -> Result<(), VideoEncoderError> {
        if self.is_video_disabled { return Err(VideoEncoderError::VideoDisabled); }
        if self.is_audio_disabled { return Err(VideoEncoderError::AudioDisabled); }
        let timestamp = frame.timestamp().Duration;
        let mut buffer = frame.buffer()?;
        self.send_frame_buffer(buffer.as_nopadding_buffer()?, timestamp)?;
        self.send_audio_buffer(audio_buffer, timestamp)
    }

    /// Sends a video frame to the video encoder for encoding.
    ///
    /// # Arguments
    ///
    /// * `buffer` - A reference to the frame byte slice to be encoded. The Windows API expects this to be BGRA and bottom-to-top.
    /// * `timestamp` - The timestamp of the frame, in 100-nanosecond units.
    ///
    /// # Returns
    ///
    /// Returns `Ok(())` if the frame is successfully sent for encoding, or a `VideoEncoderError`
    /// if an error occurs.
    #[inline]
    pub fn send_frame_buffer(
        &mut self,
        buffer: &[u8],
        timestamp: i64,
    ) -> Result<(), VideoEncoderError> {
        if self.is_video_disabled {
            return Err(VideoEncoderError::VideoDisabled);
        }

        let frame_timestamp = timestamp;
        let timestamp = match self.first_timestamp {
            Some(timestamp) => TimeSpan { Duration: frame_timestamp - timestamp.Duration },
            None => {
                let timestamp = frame_timestamp;
                self.first_timestamp = Some(TimeSpan { Duration: timestamp });
                TimeSpan { Duration: 0 }
            }
        };

        self.frame_sender.send(Some((
            VideoEncoderSource::Buffer((SendDirectX::new(buffer.as_ptr()), buffer.len())),
            timestamp,
        )))?;

        let (lock, cvar) = &*self.frame_notify;
        let mut processed = lock.lock();
        while !*processed && !self.error_notify.load(atomic::Ordering::Acquire) {
            cvar.wait(&mut processed);
        }
        *processed = false;
        drop(processed);

        if self.error_notify.load(atomic::Ordering::Relaxed) {
            if let Some(transcode_thread) = self.transcode_thread.take() {
                transcode_thread.join().expect("Failed to join transcode thread")?;
            }
        }

        Ok(())
    }

    /// Sends a video audio to the video encoder for encoding.
    ///
    /// # Arguments
    ///
    /// * `buffer` - A reference to the audio byte slice to be encoded.
    /// * `timestamp` - The timestamp of the audio buffer, in 100-nanosecond units.
    ///
    /// # Returns
    ///
    /// Returns `Ok(())` if the frame is successfully sent for encoding, or a `VideoEncoderError`
    /// if an error occurs.
    #[inline]
    pub fn send_audio_buffer(
        &mut self,
        buffer: &[u8],
        timestamp: i64,
    ) -> Result<(), VideoEncoderError> {
        if self.is_audio_disabled {
            return Err(VideoEncoderError::AudioDisabled);
        }

        let audio_timestamp = timestamp;
        let timestamp = match self.first_timestamp {
            Some(timestamp) => TimeSpan { Duration: audio_timestamp - timestamp.Duration },
            None => {
                let timestamp = audio_timestamp;
                self.first_timestamp = Some(TimeSpan { Duration: timestamp });
                TimeSpan { Duration: 0 }
            }
        };

        self.audio_sender.send(Some((
            AudioEncoderSource::Buffer((SendDirectX::new(buffer.as_ptr()), buffer.len())),
            timestamp,
        )))?;

        let (lock, cvar) = &*self.audio_notify;
        let mut processed = lock.lock();
        while !*processed && !self.error_notify.load(atomic::Ordering::Acquire) {
            cvar.wait(&mut processed);
        }
        *processed = false;
        drop(processed);

        if self.error_notify.load(atomic::Ordering::Relaxed) {
            if let Some(transcode_thread) = self.transcode_thread.take() {
                transcode_thread.join().expect("Failed to join transcode thread")?;
            }
        }

        Ok(())
    }

    /// Finishes encoding the video and performs any necessary cleanup.
    ///
    /// # Returns
    ///
    /// Returns `Ok(())` if the encoding is successfully finished, or a `VideoEncoderError` if an
    /// error occurs.
    #[inline]
    pub fn finish(mut self) -> Result<(), VideoEncoderError> {
        self.frame_sender.send(None)?;
        self.audio_sender.send(None)?;

        if let Some(transcode_thread) = self.transcode_thread.take() {
            transcode_thread.join().expect("Failed to join transcode thread")?;
        }

        self.media_stream_source.RemoveStarting(self.starting)?;
        self.media_stream_source.RemoveSampleRequested(self.sample_requested)?;

        Ok(())
    }
}

impl Drop for WinRtVideoEncoder {
    #[inline]
    fn drop(&mut self) {
        let _ = self.frame_sender.send(None);
        let _ = self.audio_sender.send(None);

        if let Some(transcode_thread) = self.transcode_thread.take() {
            let _ = transcode_thread.join();
        }
    }
}

#[allow(clippy::non_send_fields_in_send_ty)]
unsafe impl Send for WinRtVideoEncoder {}


/// File video capture uses tracked Media Foundation samples. Other public
/// encoding modes keep their existing WinRT implementation.
pub struct VideoEncoder {
    inner: EncoderBackend,
}

enum EncoderBackend {
    Tracked(tracked_encoder::TrackedEncoder),
    WinRt(WinRtVideoEncoder),
}

impl VideoEncoder {
    pub fn new<P: AsRef<Path>>(
        video: VideoSettingsBuilder,
        audio: AudioSettingsBuilder,
        container: ContainerSettingsBuilder,
        path: P,
    ) -> Result<Self, VideoEncoderError> {
        let inner = if !video.disabled
            && audio.disabled
            && container.sub_type == ContainerSettingsSubType::MPEG4
            && matches!(
                video.sub_type,
                VideoSettingsSubType::H264 | VideoSettingsSubType::HEVC
            ) {
            EncoderBackend::Tracked(tracked_encoder::TrackedEncoder::new(video, path.as_ref())?)
        } else {
            EncoderBackend::WinRt(WinRtVideoEncoder::new(video, audio, container, path)?)
        };
        Ok(Self { inner })
    }

    pub fn new_from_stream(
        video: VideoSettingsBuilder,
        audio: AudioSettingsBuilder,
        container: ContainerSettingsBuilder,
        stream: IRandomAccessStream,
    ) -> Result<Self, VideoEncoderError> {
        Ok(Self {
            inner: EncoderBackend::WinRt(WinRtVideoEncoder::new_from_stream(
                video, audio, container, stream,
            )?),
        })
    }

    pub fn send_frame(&mut self, frame: &mut Frame) -> Result<(), VideoEncoderError> {
        match &mut self.inner {
            EncoderBackend::Tracked(encoder) => encoder.send_frame(frame),
            EncoderBackend::WinRt(encoder) => encoder.send_frame(frame),
        }
    }

    pub fn send_frame_with_audio(
        &mut self,
        frame: &mut Frame,
        audio: &[u8],
    ) -> Result<(), VideoEncoderError> {
        match &mut self.inner {
            EncoderBackend::Tracked(_) => Err(VideoEncoderError::AudioDisabled),
            EncoderBackend::WinRt(encoder) => encoder.send_frame_with_audio(frame, audio),
        }
    }

    pub fn send_frame_buffer(
        &mut self,
        buffer: &[u8],
        timestamp: i64,
    ) -> Result<(), VideoEncoderError> {
        match &mut self.inner {
            EncoderBackend::Tracked(encoder) => encoder.send_frame_buffer(buffer, timestamp),
            EncoderBackend::WinRt(encoder) => encoder.send_frame_buffer(buffer, timestamp),
        }
    }

    pub fn send_audio_buffer(
        &mut self,
        buffer: &[u8],
        timestamp: i64,
    ) -> Result<(), VideoEncoderError> {
        match &mut self.inner {
            EncoderBackend::Tracked(_) => Err(VideoEncoderError::AudioDisabled),
            EncoderBackend::WinRt(encoder) => encoder.send_audio_buffer(buffer, timestamp),
        }
    }

    pub fn finish(self) -> Result<(), VideoEncoderError> {
        match self.inner {
            EncoderBackend::Tracked(encoder) => encoder.finish(),
            EncoderBackend::WinRt(encoder) => encoder.finish(),
        }
    }
}

unsafe impl Send for VideoEncoder {}

mod tracked_encoder {
    use super::*;
    use std::mem::ManuallyDrop;
    use std::time::Duration;
    use windows::core::{IUnknown, PCWSTR};
    use windows::Win32::Foundation::{E_NOTIMPL, RECT};
    use windows::Win32::Graphics::Direct3D11::*;
    use windows::Win32::Graphics::Dxgi::Common::{
        DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_FORMAT_NV12, DXGI_RATIONAL, DXGI_SAMPLE_DESC,
    };
    use windows::Win32::Graphics::Dxgi::IDXGISurface;
    use windows::Win32::Media::MediaFoundation::*;
    use windows::Win32::System::Com::{CoInitializeEx, CoUninitialize, COINIT_MULTITHREADED};
    use windows::Win32::System::WinRT::Direct3D11::CreateDirect3D11SurfaceFromDXGISurface;

    const POOL_LIMIT: usize = 8;

    struct Configuration {
        path: std::path::PathBuf,
        width: u32,
        height: u32,
        input_width: u32,
        input_height: u32,
        frame_rate: u32,
        bitrate: u32,
        subtype: VideoSettingsSubType,
    }

    struct Slot {
        texture: ID3D11Texture2D,
        view: ID3D11VideoProcessorOutputView,
    }

    struct Lease {
        index: usize,
        release: SnapshotRelease,
        returned: AtomicBool,
    }

    impl Lease {
        fn return_slot(&self) {
            if !self.returned.swap(true, atomic::Ordering::AcqRel) {
                let (available, ready) = &*self.release;
                available.lock().push_back(self.index);
                ready.notify_one();
            }
        }
    }

    impl Drop for Lease {
        fn drop(&mut self) {
            self.return_slot();
        }
    }

    #[windows::core::implement(IMFAsyncCallback)]
    struct SampleReleased {
        lease: Arc<Lease>,
    }

    impl IMFAsyncCallback_Impl for SampleReleased_Impl {
        fn GetParameters(&self, _: *mut u32, _: *mut u32) -> windows::core::Result<()> {
            Err(E_NOTIMPL.into())
        }
        fn Invoke(&self, _: windows::core::Ref<'_, IMFAsyncResult>) -> windows::core::Result<()> {
            self.lease.return_slot();
            Ok(())
        }
    }

    struct PendingFrame {
        texture: SendDirectX<ID3D11Texture2D>,
        lease: Arc<Lease>,
        timestamp: i64,
        duration: i64,
    }

    struct VideoProcessor {
        device: ID3D11Device,
        context: ID3D11DeviceContext,
        video_device: ID3D11VideoDevice,
        video_context: ID3D11VideoContext,
        enumerator: ID3D11VideoProcessorEnumerator,
        processor: ID3D11VideoProcessor,
    }

    impl VideoProcessor {
        fn new(device: ID3D11Device, config: &Configuration) -> Result<Self, VideoEncoderError> {
            unsafe {
                let context = device.GetImmediateContext()?;
                let protected: ID3D11Multithread = context.cast()?;
                let _ = protected.SetMultithreadProtected(true);
                let video_device: ID3D11VideoDevice = device.cast()?;
                let video_context: ID3D11VideoContext = context.cast()?;
                let description = D3D11_VIDEO_PROCESSOR_CONTENT_DESC {
                    InputFrameFormat: D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE,
                    InputFrameRate: DXGI_RATIONAL {
                        Numerator: config.frame_rate,
                        Denominator: 1,
                    },
                    InputWidth: config.input_width,
                    InputHeight: config.input_height,
                    OutputFrameRate: DXGI_RATIONAL {
                        Numerator: config.frame_rate,
                        Denominator: 1,
                    },
                    OutputWidth: config.width,
                    OutputHeight: config.height,
                    Usage: D3D11_VIDEO_USAGE_OPTIMAL_SPEED,
                };
                let enumerator = video_device.CreateVideoProcessorEnumerator(&description)?;
                let processor = video_device.CreateVideoProcessor(&enumerator, 0)?;
                let source = RECT {
                    left: 0,
                    top: 0,
                    right: config.input_width as i32,
                    bottom: config.input_height as i32,
                };
                let destination = RECT {
                    left: 0,
                    top: 0,
                    right: config.width as i32,
                    bottom: config.height as i32,
                };
                video_context.VideoProcessorSetStreamFrameFormat(
                    &processor,
                    0,
                    D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE,
                );
                video_context.VideoProcessorSetStreamSourceRect(&processor, 0, true, Some(&source));
                video_context.VideoProcessorSetStreamDestRect(
                    &processor,
                    0,
                    true,
                    Some(&destination),
                );
                video_context.VideoProcessorSetStreamAutoProcessingMode(&processor, 0, false);
                Ok(Self {
                    device,
                    context,
                    video_device,
                    video_context,
                    enumerator,
                    processor,
                })
            }
        }

        fn allocate(&self, config: &Configuration) -> Result<Slot, VideoEncoderError> {
            unsafe {
                let description = D3D11_TEXTURE2D_DESC {
                    Width: config.width,
                    Height: config.height,
                    MipLevels: 1,
                    ArraySize: 1,
                    Format: DXGI_FORMAT_NV12,
                    SampleDesc: DXGI_SAMPLE_DESC {
                        Count: 1,
                        Quality: 0,
                    },
                    Usage: D3D11_USAGE_DEFAULT,
                    BindFlags: D3D11_BIND_RENDER_TARGET.0 as u32,
                    ..Default::default()
                };
                let mut texture = None;
                self.device
                    .CreateTexture2D(&description, None, Some(&mut texture))?;
                let texture = texture.unwrap();
                let description = D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC {
                    ViewDimension: D3D11_VPOV_DIMENSION_TEXTURE2D,
                    Anonymous: D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC_0 {
                        Texture2D: D3D11_TEX2D_VPOV { MipSlice: 0 },
                    },
                };
                let mut view = None;
                self.video_device.CreateVideoProcessorOutputView(
                    &texture,
                    &self.enumerator,
                    &description,
                    Some(&mut view),
                )?;
                Ok(Slot {
                    texture,
                    view: view.unwrap(),
                })
            }
        }

        fn convert(
            &self,
            source: &ID3D11Texture2D,
            destination: &Slot,
        ) -> Result<(), VideoEncoderError> {
            unsafe {
                let description = D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC {
                    FourCC: 0,
                    ViewDimension: D3D11_VPIV_DIMENSION_TEXTURE2D,
                    Anonymous: D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC_0 {
                        Texture2D: D3D11_TEX2D_VPIV {
                            MipSlice: 0,
                            ArraySlice: 0,
                        },
                    },
                };
                let mut view = None;
                self.video_device.CreateVideoProcessorInputView(
                    source,
                    &self.enumerator,
                    &description,
                    Some(&mut view),
                )?;
                let mut stream = D3D11_VIDEO_PROCESSOR_STREAM {
                    Enable: true.into(),
                    pInputSurface: ManuallyDrop::new(view),
                    ..Default::default()
                };
                let result = self.video_context.VideoProcessorBlt(
                    &self.processor,
                    &destination.view,
                    0,
                    std::slice::from_ref(&stream),
                );
                ManuallyDrop::drop(&mut stream.pInputSurface);
                result?;
                Ok(())
            }
        }
    }

    struct MediaRuntime;
    impl MediaRuntime {
        fn initialize() -> Result<Self, VideoEncoderError> {
            unsafe {
                CoInitializeEx(None, COINIT_MULTITHREADED).ok()?;
                if let Err(error) = MFStartup(MF_VERSION, MFSTARTUP_FULL) {
                    CoUninitialize();
                    return Err(error.into());
                }
            }
            Ok(Self)
        }
    }
    impl Drop for MediaRuntime {
        fn drop(&mut self) {
            unsafe {
                let _ = MFShutdown();
                CoUninitialize();
            }
        }
    }

    fn create_writer(
        config: &Configuration,
        device: &ID3D11Device,
    ) -> Result<(IMFSinkWriter, u32), VideoEncoderError> {
        unsafe {
            let mut token = 0;
            let mut manager = None;
            MFCreateDXGIDeviceManager(&mut token, &mut manager)?;
            let manager = manager.unwrap();
            manager.ResetDevice(device, token)?;
            let mut attributes = None;
            MFCreateAttributes(&mut attributes, 4)?;
            let attributes = attributes.unwrap();
            attributes.SetUnknown(&MF_SINK_WRITER_D3D_MANAGER, &manager)?;
            attributes.SetUINT32(&MF_READWRITE_ENABLE_HARDWARE_TRANSFORMS, 1)?;
            attributes.SetUINT32(&MF_SINK_WRITER_DISABLE_THROTTLING, 1)?;
            attributes.SetUINT32(&MF_LOW_LATENCY, 1)?;
            let wide: Vec<u16> = config
                .path
                .to_string_lossy()
                .encode_utf16()
                .chain(Some(0))
                .collect();
            let writer = MFCreateSinkWriterFromURL(
                PCWSTR(wide.as_ptr()),
                None::<&IMFByteStream>,
                &attributes,
            )?;
            let output = MFCreateMediaType()?;
            output.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)?;
            output.SetGUID(
                &MF_MT_SUBTYPE,
                if config.subtype == VideoSettingsSubType::HEVC {
                    &MFVideoFormat_HEVC
                } else {
                    &MFVideoFormat_H264
                },
            )?;
            output.SetUINT32(&MF_MT_AVG_BITRATE, config.bitrate)?;
            output.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)?;
            output.SetUINT64(
                &MF_MT_FRAME_SIZE,
                (u64::from(config.width) << 32) | u64::from(config.height),
            )?;
            output.SetUINT64(&MF_MT_FRAME_RATE, (u64::from(config.frame_rate) << 32) | 1)?;
            output.SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, (1u64 << 32) | 1)?;
            let stream = writer.AddStream(&output)?;
            let input = MFCreateMediaType()?;
            input.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)?;
            input.SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_NV12)?;
            input.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)?;
            input.SetUINT64(
                &MF_MT_FRAME_SIZE,
                (u64::from(config.width) << 32) | u64::from(config.height),
            )?;
            input.SetUINT64(&MF_MT_FRAME_RATE, (u64::from(config.frame_rate) << 32) | 1)?;
            input.SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, (1u64 << 32) | 1)?;
            writer.SetInputMediaType(stream, &input, None::<&IMFAttributes>)?;
            writer.BeginWriting()?;
            Ok((writer, stream))
        }
    }

    pub(super) struct TrackedEncoder {
        config: Configuration,
        processor: Option<VideoProcessor>,
        slots: Vec<Slot>,
        release: SnapshotRelease,
        sender: Option<mpsc::SyncSender<Option<PendingFrame>>>,
        worker: Option<JoinHandle<Result<(), VideoEncoderError>>>,
        failed: Arc<AtomicBool>,
        first_timestamp: Option<i64>,
    }

    impl TrackedEncoder {
        pub(super) fn new(
            settings: VideoSettingsBuilder,
            path: &Path,
        ) -> Result<Self, VideoEncoderError> {
            if settings.width == 0
                || settings.height == 0
                || settings.width % 2 != 0
                || settings.height % 2 != 0
            {
                return Err(VideoEncoderError::NativeEncodingError(
                    "Encoded video requires positive even dimensions".into(),
                ));
            }
            File::create(path)?;
            Ok(Self {
                config: Configuration {
                    path: fs::canonicalize(path)?,
                    width: settings.width,
                    height: settings.height,
                    input_width: settings.input_width,
                    input_height: settings.input_height,
                    frame_rate: settings.frame_rate.max(1),
                    bitrate: settings.bitrate,
                    subtype: settings.sub_type,
                },
                processor: None,
                slots: Vec::new(),
                release: Arc::new((Mutex::new(VecDeque::new()), Condvar::new())),
                sender: None,
                worker: None,
                failed: Arc::new(AtomicBool::new(false)),
                first_timestamp: None,
            })
        }

        fn initialize(&mut self, frame: &Frame) -> Result<(), VideoEncoderError> {
            let device: ID3D11Device = unsafe { frame.as_raw_texture().GetDevice()? };
            self.processor = Some(VideoProcessor::new(device.clone(), &self.config)?);
            let config = Configuration {
                path: self.config.path.clone(),
                width: self.config.width,
                height: self.config.height,
                input_width: self.config.input_width,
                input_height: self.config.input_height,
                frame_rate: self.config.frame_rate,
                bitrate: self.config.bitrate,
                subtype: self.config.subtype,
            };
            let (sender, receiver) = mpsc::sync_channel::<Option<PendingFrame>>(POOL_LIMIT);
            let (ready_sender, ready_receiver) = mpsc::sync_channel(1);
            let failed = self.failed.clone();
            let device = SendDirectX::new(device);
            self.worker = Some(thread::spawn(move || {
                let result: Result<(), VideoEncoderError> = (|| {
                    let runtime = MediaRuntime::initialize()?;
                    let (writer, stream) = create_writer(&config, &device.0)?;
                    let _ = ready_sender.send(Ok::<(), String>(()));
                    while let Ok(Some(frame)) = receiver.recv() {
                        unsafe {
                            let sample = MFCreateVideoSampleFromSurface(None::<&IUnknown>)?;
                            let buffer = MFCreateDXGISurfaceBuffer(
                                &ID3D11Texture2D::IID,
                                &frame.texture.0,
                                0,
                                false,
                            )?;
                            buffer.SetCurrentLength(buffer.GetMaxLength()?)?;
                            sample.AddBuffer(&buffer)?;
                            sample.SetSampleTime(frame.timestamp)?;
                            sample.SetSampleDuration(frame.duration)?;
                            let tracked: IMFTrackedSample = sample.cast()?;
                            let callback: IMFAsyncCallback =
                                SampleReleased { lease: frame.lease }.into();
                            tracked.SetAllocator(&callback, None::<&IUnknown>)?;
                            writer.WriteSample(stream, &sample).map_err(|error| {
                                VideoEncoderError::NativeEncodingError(format!(
                                    "Write GPU sample: {error}"
                                ))
                            })?;
                        }
                    }
                    unsafe {
                        writer.Finalize()?;
                    }
                    drop(writer);
                    drop(runtime);
                    Ok(())
                })();
                if let Err(ref error) = result {
                    failed.store(true, atomic::Ordering::Release);
                    let _ = ready_sender.send(Err(error.to_string()));
                }
                result
            }));
            self.sender = Some(sender);
            match ready_receiver.recv_timeout(Duration::from_secs(8)) {
                Ok(Ok(())) => Ok(()),
                Ok(Err(message)) => Err(VideoEncoderError::NativeEncodingError(message)),
                Err(error) => Err(VideoEncoderError::NativeEncodingError(format!(
                    "Encoder initialization did not complete: {error}"
                ))),
            }
        }

        pub(super) fn send_frame(&mut self, frame: &mut Frame) -> Result<(), VideoEncoderError> {
            if self.failed.load(atomic::Ordering::Acquire) {
                return Err(VideoEncoderError::NativeEncodingError(
                    "Encoder worker stopped after an encoding error".into(),
                ));
            }
            if frame.width() != self.config.input_width
                || frame.height() != self.config.input_height
            {
                return Err(VideoEncoderError::NativeEncodingError(
                    "Capture geometry changed".into(),
                ));
            }
            if self.sender.is_none() {
                self.initialize(frame)?;
            }
            let processor = self.processor.as_ref().unwrap();
            let device: ID3D11Device = unsafe { frame.as_raw_texture().GetDevice()? };
            if device != processor.device {
                return Err(VideoEncoderError::NativeEncodingError(
                    "Capture device changed".into(),
                ));
            }
            let reusable = self.release.0.lock().pop_front();
            let index = if let Some(index) = reusable {
                index
            } else if self.slots.len() < POOL_LIMIT {
                self.slots.push(processor.allocate(&self.config)?);
                self.slots.len() - 1
            } else {
                return Err(VideoEncoderError::FrameBackpressure);
            };
            let lease = Arc::new(Lease {
                index,
                release: self.release.clone(),
                returned: AtomicBool::new(false),
            });
            processor.convert(unsafe { frame.as_raw_texture() }, &self.slots[index])?;
            let source_time = frame.timestamp().Duration;
            let first = *self.first_timestamp.get_or_insert(source_time);
            let frame = PendingFrame {
                texture: SendDirectX::new(self.slots[index].texture.clone()),
                lease,
                timestamp: source_time - first,
                duration: 10_000_000 / i64::from(self.config.frame_rate),
            };
            self.sender
                .as_ref()
                .unwrap()
                .try_send(Some(frame))
                .map_err(|error| match error {
                    mpsc::TrySendError::Full(_) => VideoEncoderError::FrameBackpressure,
                    mpsc::TrySendError::Disconnected(_) => {
                        VideoEncoderError::NativeEncodingError("Encoder worker disconnected".into())
                    }
                })
        }

        pub(super) fn send_frame_buffer(
            &mut self,
            bytes: &[u8],
            timestamp: i64,
        ) -> Result<(), VideoEncoderError> {
            let width = self.config.input_width as usize;
            let height = self.config.input_height as usize;
            if bytes.len() != width * height * 4 {
                return Err(VideoEncoderError::NativeEncodingError(
                    "Invalid BGRA buffer size".into(),
                ));
            }
            let (device, context) = if let Some(processor) = &self.processor {
                (processor.device.clone(), processor.context.clone())
            } else {
                crate::d3d11::create_d3d_device()
                    .map_err(|error| VideoEncoderError::NativeEncodingError(error.to_string()))?
            };
            let mut top_down = Vec::with_capacity(bytes.len());
            for row in bytes.chunks_exact(width * 4).rev() {
                top_down.extend_from_slice(row);
            }
            unsafe {
                let description = D3D11_TEXTURE2D_DESC {
                    Width: width as u32,
                    Height: height as u32,
                    MipLevels: 1,
                    ArraySize: 1,
                    Format: DXGI_FORMAT_B8G8R8A8_UNORM,
                    SampleDesc: DXGI_SAMPLE_DESC {
                        Count: 1,
                        Quality: 0,
                    },
                    Usage: D3D11_USAGE_DEFAULT,
                    BindFlags: (D3D11_BIND_SHADER_RESOURCE.0 | D3D11_BIND_RENDER_TARGET.0) as u32,
                    ..Default::default()
                };
                let data = D3D11_SUBRESOURCE_DATA {
                    pSysMem: top_down.as_ptr().cast(),
                    SysMemPitch: (width * 4) as u32,
                    SysMemSlicePitch: 0,
                };
                let mut texture = None;
                device.CreateTexture2D(&description, Some(&data), Some(&mut texture))?;
                let texture = texture.unwrap();
                let dxgi: IDXGISurface = texture.cast()?;
                let surface: IDirect3DSurface =
                    CreateDirect3D11SurfaceFromDXGISurface(&dxgi)?.cast()?;
                let mut buffer = Vec::new();
                let mut frame = Frame::new(
                    &device,
                    surface,
                    texture,
                    TimeSpan {
                        Duration: timestamp,
                    },
                    &context,
                    &mut buffer,
                    width as u32,
                    height as u32,
                    ColorFormat::Bgra8,
                    None,
                );
                self.send_frame(&mut frame)
            }
        }

        pub(super) fn finish(mut self) -> Result<(), VideoEncoderError> {
            if let Some(sender) = self.sender.take() {
                let _ = sender.send(None);
            }
            if let Some(worker) = self.worker.take() {
                return worker.join().map_err(|_| {
                    VideoEncoderError::NativeEncodingError("Encoder worker panicked".into())
                })?;
            }
            Err(VideoEncoderError::NativeEncodingError(
                "Recording did not receive a frame".into(),
            ))
        }
    }

    impl Drop for TrackedEncoder {
        fn drop(&mut self) {
            if let Some(sender) = self.sender.take() {
                let _ = sender.send(None);
            }
            if let Some(worker) = self.worker.take() {
                let _ = worker.join();
            }
        }
    }
}

#[cfg(test)]
mod native_tests {
    use super::*;
    use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
    use windows::Win32::Graphics::Direct3D11::*;
    use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT_B8G8R8A8_UNORM, DXGI_SAMPLE_DESC};
    use windows::Win32::Graphics::Dxgi::IDXGISurface;
    use windows::Win32::System::WinRT::Direct3D11::CreateDirect3D11SurfaceFromDXGISurface;
    use windows::Win32::System::WinRT::{RoInitialize, RO_INIT_MULTITHREADED};

    #[test]
    fn synthetic_gpu_frames_recycle_only_after_processing() {
        assert_numbered_frames(VideoSettingsSubType::H264, 640, 360, 48);
    }

    #[test]
    fn synthetic_hevc_gpu_frames_keep_their_numbered_pixels() {
        assert_numbered_frames(VideoSettingsSubType::HEVC, 640, 360, 48);
    }

    #[test]
    fn sustained_gpu_scaling_keeps_numbered_pixels_and_output_geometry() {
        assert_numbered_frames(VideoSettingsSubType::H264, 320, 180, 240);
    }

    fn assert_numbered_frames(
        codec: VideoSettingsSubType,
        output_width: u32,
        output_height: u32,
        frame_count: i64,
    ) {
        unsafe { RoInitialize(RO_INIT_MULTITHREADED) }
            .expect("Initialize WinRT for generated frames");
        let (device, context) =
            crate::d3d11::create_d3d_device().expect("Create isolated D3D11 device");
        let multithread: ID3D11Multithread = context.cast().unwrap();
        let _ = unsafe { multithread.SetMultithreadProtected(true) };
        let descriptor = D3D11_TEXTURE2D_DESC {
            Width: 640,
            Height: 360,
            MipLevels: 1,
            ArraySize: 1,
            Format: DXGI_FORMAT_B8G8R8A8_UNORM,
            SampleDesc: DXGI_SAMPLE_DESC {
                Count: 1,
                Quality: 0,
            },
            Usage: D3D11_USAGE_DEFAULT,
            BindFlags: (D3D11_BIND_SHADER_RESOURCE.0 | D3D11_BIND_RENDER_TARGET.0) as u32,
            MiscFlags: D3D11_RESOURCE_MISC_SHARED.0 as u32,
            ..Default::default()
        };
        let mut texture = None;
        unsafe { device.CreateTexture2D(&descriptor, None, Some(&mut texture)) }.unwrap();
        let texture = texture.unwrap();
        let surface: IDXGISurface = texture.cast().unwrap();
        let surface: IDirect3DSurface = unsafe { CreateDirect3D11SurfaceFromDXGISurface(&surface) }
            .unwrap()
            .cast()
            .unwrap();
        let filename = format!(
            "runlog-generated-{}-{}.mp4",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        );
        let path = std::env::temp_dir().join(filename);
        let mut encoder = VideoEncoder::new(
            VideoSettingsBuilder::new(output_width, output_height)
                .input_size(640, 360)
                .sub_type(codec)
                .bitrate(1_000_000)
                .frame_rate(30),
            AudioSettingsBuilder::default().disabled(true),
            ContainerSettingsBuilder::default(),
            &path,
        )
        .expect("Create encoder for generated surfaces");
        let mut buffer = Vec::new();
        let mut pixels = vec![0u8; 640 * 360 * 4];
        let mut submitted = 0;
        'frames: for index in 0..frame_count {
            for pixel in pixels.chunks_exact_mut(4) {
                pixel.copy_from_slice(&[0, 0, (10 + index % 48 * 5) as u8, 255]);
            }
            unsafe {
                context.UpdateSubresource(&texture, 0, None, pixels.as_ptr().cast(), 640 * 4, 0)
            };
            let deadline = Instant::now() + Duration::from_secs(5);
            loop {
                let mut frame = Frame::new(
                    &device,
                    surface.clone(),
                    texture.clone(),
                    TimeSpan {
                        Duration: index * 333_333,
                    },
                    &context,
                    &mut buffer,
                    640,
                    360,
                    ColorFormat::Bgra8,
                    None,
                );
                match encoder.send_frame(&mut frame) {
                    Ok(()) => {
                        submitted += 1;
                        break;
                    }
                    Err(VideoEncoderError::FrameBackpressure) if Instant::now() < deadline => {
                        std::thread::sleep(Duration::from_millis(10))
                    }
                    Err(error) => {
                        eprintln!("Generated frame {index} rejected: {error}");
                        break 'frames;
                    }
                }
            }
        }
        let mut resized_texture = None;
        let resized_description = D3D11_TEXTURE2D_DESC {
            Width: 320,
            Height: 180,
            ..descriptor
        };
        unsafe { device.CreateTexture2D(&resized_description, None, Some(&mut resized_texture)) }
            .unwrap();
        let resized_texture = resized_texture.unwrap();
        let resized_dxgi: IDXGISurface = resized_texture.cast().unwrap();
        let resized_surface: IDirect3DSurface =
            unsafe { CreateDirect3D11SurfaceFromDXGISurface(&resized_dxgi) }
                .unwrap()
                .cast()
                .unwrap();
        let mut resized = Frame::new(
            &device,
            resized_surface,
            resized_texture.clone(),
            TimeSpan {
                Duration: frame_count * 333_333,
            },
            &context,
            &mut buffer,
            320,
            180,
            ColorFormat::Bgra8,
            None,
        );
        assert!(
            encoder.send_frame(&mut resized).is_err(),
            "A resized source must rotate the encoder before writing"
        );
        assert!(
            resized.copy_to_encoder_snapshot(&texture).is_err(),
            "Mismatched CopyResource must be rejected"
        );
        drop(resized);
        let (other_device, other_context) = crate::d3d11::create_d3d_device().unwrap();
        let mut other_texture = None;
        unsafe { other_device.CreateTexture2D(&descriptor, None, Some(&mut other_texture)) }
            .unwrap();
        let other_texture = other_texture.unwrap();
        let other_dxgi: IDXGISurface = other_texture.cast().unwrap();
        let other_surface: IDirect3DSurface =
            unsafe { CreateDirect3D11SurfaceFromDXGISurface(&other_dxgi) }
                .unwrap()
                .cast()
                .unwrap();
        let mut other_frame = Frame::new(
            &other_device,
            other_surface,
            other_texture,
            TimeSpan {
                Duration: frame_count * 333_333,
            },
            &other_context,
            &mut buffer,
            640,
            360,
            ColorFormat::Bgra8,
            None,
        );
        assert!(
            encoder.send_frame(&mut other_frame).is_err(),
            "A new D3D device requires a new encoder"
        );
        encoder.finish().expect("Finalize generated frames");
        assert_eq!(
            submitted, frame_count,
            "All generated frames must progress before finalization"
        );
        let decoded = std::process::Command::new("ffmpeg")
            .args(["-hide_banner", "-loglevel", "error", "-i"])
            .arg(&path)
            .args([
                "-vf",
                "scale=1:1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ])
            .output()
            .unwrap();
        assert!(
            decoded.status.success(),
            "{}",
            String::from_utf8_lossy(&decoded.stderr)
        );
        assert_eq!(decoded.stdout.len() / 3, frame_count as usize);
        let geometry = std::process::Command::new("ffprobe")
            .args([
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=p=0",
            ])
            .arg(&path)
            .output()
            .unwrap();
        assert_eq!(
            String::from_utf8_lossy(&geometry.stdout).trim(),
            format!("{output_width},{output_height}")
        );
        for (index, pixel) in decoded.stdout.chunks_exact(3).enumerate() {
            let expected: i16 = (10 + index % 48 * 5) as i16;
            assert!(
                (i16::from(pixel[0]) - expected).abs() < 25,
                "Frame {index} was overwritten: red={}",
                pixel[0]
            );
        }
        std::fs::remove_file(path).unwrap();
    }
}
