use std::io::{self, BufRead, Write};
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use windows_capture::capture::{Context, GraphicsCaptureApiHandler};
use windows_capture::encoder::{
    AudioSettingsBuilder, ContainerSettingsBuilder, VideoEncoder, VideoEncoderError,
    VideoSettingsBuilder, VideoSettingsSubType,
};
use windows_capture::frame::Frame;
use windows_capture::graphics_capture_api::InternalCaptureControl;
use windows_capture::settings::{
    ColorFormat, CursorCaptureSettings, DirtyRegionSettings, DrawBorderSettings,
    MinimumUpdateIntervalSettings, SecondaryWindowSettings, Settings,
};
use windows_capture::window::Window;

use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::Common::DXGI_SAMPLE_DESC;

mod readback;
use readback::{LatestFrame, ReadbackPump};

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

/// Detection cadence is independent of encoded video FPS.
const OCR_INTERVAL_MS: u64 = 500;
// Initial JPEG buffer capacity
const JPEG_BUF_CAPACITY: usize = 64 * 1024;
/// JPEG encoding quality (1-100). Used for OCR region crops and the preview
/// frame; kept high so winocr reads small HUD text cleanly (JPEG artifacts at
/// lower Q hurt thin glyphs). Override per-run with RUNLOG_OCR_QUALITY.
const JPEG_QUALITY: u8 = 95;
/// JPEG quality for full-resolution screenshot saves
const SCREENSHOT_JPEG_QUALITY: u8 = 90;

// Detection runs on the small region crops; full preview frames only feed the
// UI (polled every 2s) and screenshot saves, so they ship on a slow cadence.
// Python can request a fresh one at any time with the `frame_now` command.
/// Full-frame cadence in OCR ticks while in menus (~2s at the 0.5s tick)
const FULL_FRAME_EVERY_MENU_TICKS: u64 = 4;
/// Full-frame cadence in OCR ticks while recording (~6s at the 3s tick)
const FULL_FRAME_EVERY_RECORD_TICKS: u64 = 2;

// ---------------------------------------------------------------------------
// OCR scan regions — must match backend/app/detection/ocr.py
//
// Cropping at the source means the per-tick CPU work (mapped-memory copy,
// BGRA→RGB conversion, JPEG encode, base64, IPC) touches ~18% of the frame
// instead of all of it. The deploy region doubles as the postgame/center
// region on the Python side; HUD provides a persistent in-run signal.
// ---------------------------------------------------------------------------

#[derive(Clone)]
struct RegionDef {
    name: String,
    x1: f32,
    y1: f32,
    x2: f32,
    y2: f32,
}

impl RegionDef {
    fn pixel_box(&self, width: u32, height: u32) -> Option<D3D11_BOX> {
        let left = ((width as f32 * self.x1) as u32).min(width);
        let right = ((width as f32 * self.x2) as u32).min(width);
        let top = ((height as f32 * self.y1) as u32).min(height);
        let bottom = ((height as f32 * self.y2) as u32).min(height);
        (left < right && top < bottom).then_some(D3D11_BOX {
            left, top, right, bottom, front: 0, back: 1,
        })
    }
}

#[derive(Deserialize)]
struct CaptureProfile {
    regions: std::collections::BTreeMap<String, [f32; 4]>,
    window_titles: Vec<String>,
    process_names: Vec<String>,
}

fn region_needed(name: &str, state: &str, killfeed: bool) -> bool {
    match state {
        "endgame" => {
            matches!(name, "endgame" | "deploy" | "lobby") || (name == "killfeed" && killfeed)
        }
        "postgame" => matches!(name, "endgame" | "deploy" | "lobby"),
        "deploy" => matches!(name, "hud" | "lobby" | "deploy"),
        _ => matches!(name, "hud" | "lobby" | "crew" | "deploy"),
    }
}

// ---------------------------------------------------------------------------
// IPC messages
// ---------------------------------------------------------------------------

#[derive(Deserialize)]
#[serde(tag = "cmd")]
enum Command {
    #[serde(rename = "start")]
    Start {
        path: String,
        bitrate: Option<u32>,
        encoder: Option<String>,
        fps: Option<u32>,
        /// When set, downscale to this height during encode. Width is derived
        /// from the live capture aspect ratio so ultrawide stays correct.
        target_height: Option<u32>,
    },
    #[serde(rename = "stop")]
    Stop,
    #[serde(rename = "screenshot")]
    Screenshot { path: String },
    #[serde(rename = "frame_now")]
    FrameNow,
    #[serde(rename = "ocr_fast")]
    OcrFast { enabled: bool },
    #[serde(rename = "detection_state")]
    DetectionState { state: String },
    #[serde(rename = "external_recording")]
    ExternalRecording { enabled: bool },
    #[serde(rename = "quit")]
    Quit,
}

#[derive(Serialize)]
#[serde(tag = "event")]
enum Event {
    #[serde(rename = "capture_rate")]
    CaptureRate { fps: Option<u32>, mode: &'static str },
    #[serde(rename = "ready")]
    Ready {
        window: String,
        width: u32,
        height: u32,
        captured_at: f64,
    },
    #[serde(rename = "geometry_changed")]
    GeometryChanged {
        width: u32,
        height: u32,
        previous_width: u32,
        previous_height: u32,
        captured_at: f64,
        device_changed: bool,
    },
    #[serde(rename = "recording_started")]
    RecordingStarted {
        path: String,
        started_at: f64,
        width: u32,
        height: u32,
        output_width: u32,
        output_height: u32,
    },
    #[serde(rename = "recording_interrupted")]
    RecordingInterrupted {
        path: String,
        reason: String,
        recoverable: bool,
    },
    #[serde(rename = "recording_failed")]
    RecordingFailed { path: String, message: String },
    #[serde(rename = "recording_progress")]
    RecordingProgress {
        path: String,
        duration: f64,
        captured_frames: u64,
        submitted_frames: u64,
        dropped_frames: u64,
        capture_fps: f64,
        submitted_fps: f64,
    },
    #[serde(rename = "recording_stopped")]
    RecordingStopped {
        path: String,
        duration: f64,
        frames: u64,
        captured_frames: u64,
        dropped_frames: u64,
        finalized: bool,
        error: Option<String>,
        started_at: f64,
        width: u32,
        height: u32,
        output_width: u32,
        output_height: u32,
        interrupted_reason: Option<String>,
        recoverable: bool,
    },
    #[serde(rename = "frame")]
    Frame {
        jpeg_base64: String,
        full_resolution: bool,
        requested: bool,
        captured_at: f64,
        width: u32,
        height: u32,
    },
    #[serde(rename = "regions")]
    Regions {
        seq: u64,
        captured_at: f64,
        width: u32,
        height: u32,
        hud: String,
        lobby: String,
        crew: String,
        deploy: String,
        endgame: String,
        killfeed: String,
    },
    #[serde(rename = "screenshot_saved")]
    ScreenshotSaved { path: String, captured_at: f64, width: u32, height: u32 },
    #[serde(rename = "error")]
    Error { message: String },
}

fn emit(event: &Event) {
    let json = match serde_json::to_string(event) {
        Ok(j) => j,
        Err(e) => {
            eprintln!("[recorder] Failed to serialize event: {}", e);
            return;
        }
    };
    let stdout = io::stdout();
    let mut out = stdout.lock();
    let _ = writeln!(out, "{}", json);
    let _ = out.flush();
}

// ---------------------------------------------------------------------------
// Shared state between IPC thread and capture callback
// ---------------------------------------------------------------------------

/// Tightly packed (or pitched) BGRA pixels handed to the worker thread.
#[derive(Clone)]
struct RawImage {
    raw: Vec<u8>,
    width: usize,
    height: usize,
    row_pitch: usize,
}

/// Work shipped from the capture callback to the worker thread. All JPEG
/// encoding, base64, and file I/O happens off the capture hot path.
enum OcrJob {
    WakeStartup,
    Frames {
        /// Downscale factor for OCR/preview output (2 for 4K capture, else 1)
        scale: usize,
        full: Option<RawImage>,
        regions: Vec<(String, RawImage)>,
        captured_at: f64,
        requested: bool,
        width: u32,
        height: u32,
    },
    SaveScreenshot {
        path: String,
        image: RawImage,
        captured_at: f64,
    },
}

fn publish_startup_job(slot: &Mutex<Option<OcrJob>>, sender: &mpsc::SyncSender<OcrJob>, job: OcrJob) {
    let displaced = slot.lock().unwrap().replace(job);
    drop(displaced); // Release old pixels outside the slot's tiny critical section.
    let _ = sender.try_send(OcrJob::WakeStartup); // Full means queued work already wakes the receiver.
}

fn prioritize_startup_job(slot: &Mutex<Option<OcrJob>>, candidate: OcrJob,
                          deferred: &mut Option<OcrJob>) -> OcrJob {
    let startup = slot.lock().unwrap().take();
    if let Some(startup) = startup {
        if !matches!(candidate, OcrJob::WakeStartup) { *deferred = Some(candidate); }
        startup
    } else { candidate }
}

fn receive_ocr_job_timed(slot: &Mutex<Option<OcrJob>>, receiver: &mpsc::Receiver<OcrJob>,
                         deferred: &mut Option<OcrJob>, wait: Option<Duration>) -> Result<OcrJob, mpsc::RecvTimeoutError> {
    let startup = slot.lock().unwrap().take();
    if let Some(startup) = startup { return Ok(startup); }
    let candidate = match deferred.take() { Some(job) => job, None => match wait {
        Some(wait) => receiver.recv_timeout(wait)?,
        None => receiver.recv().map_err(|_| mpsc::RecvTimeoutError::Disconnected)?,
    } };
    // Publishing can race the empty-slot check and the blocking receive.
    Ok(prioritize_startup_job(slot, candidate, deferred))
}

#[cfg(test)]
fn receive_ocr_job(slot: &Mutex<Option<OcrJob>>, receiver: &mpsc::Receiver<OcrJob>,
                   deferred: &mut Option<OcrJob>) -> Result<OcrJob, mpsc::RecvError> {
    receive_ocr_job_timed(slot, receiver, deferred, None).map_err(|_| mpsc::RecvError)
}

struct SharedState {
    window_title: Mutex<String>,
    should_record: AtomicBool,
    /// Mirrors whether the callback currently owns a live encoder. The control
    /// thread uses this to service stop requests even when Marathon is showing
    /// a static frame and WGC has no new FrameArrived callback to deliver.
    recording_active: AtomicBool,
    start_generation: AtomicU64,
    record_path: Mutex<Option<String>>,
    record_bitrate: Mutex<Option<u32>>,
    record_encoder: Mutex<Option<String>>,
    record_fps: AtomicU32,
    // Zero means Windows owns delivery on systems without MinUpdateInterval.
    // MAX temporarily blocks encoder startup while a rate change is in flight.
    applied_capture_fps: AtomicU32,
    /// Target output height (encoder downscales to this, width derived from
    /// live aspect ratio). None = encode at native capture resolution.
    record_target_height: Mutex<Option<u32>>,
    should_quit: AtomicBool,
    screenshot_path: Mutex<Option<String>>,
    encoded_frames: AtomicU64,
    /// Shorten the OCR interval during recording (after RUN_COMPLETE)
    ocr_fast: AtomicBool,
    /// A separate zero-copy encoder owns recording; WGC remains active only
    /// for low-cadence OCR and screenshots.
    external_recording: AtomicBool,
    /// One-shot request for a fresh full preview frame
    frame_now: AtomicBool,
    /// Coalesced worker wakes use a bounded nonblocking channel; pixels remain
    /// in the one startup slot or owned latest GPU texture rather than a FIFO.
    ocr_tx: Mutex<mpsc::SyncSender<OcrJob>>,
    startup_job: Mutex<Option<OcrJob>>,
    latest_gpu: LatestFrame,
    force_readback: AtomicBool,
    readback_count: AtomicU64,
    snapshot_errors: AtomicU64,
    /// OCR frame interval (capture frames) — env RUNLOG_OCR_INTERVAL
    ocr_interval_cfg: u64,
    regions: Vec<RegionDef>,
    detection_state: Mutex<String>,
    killfeed_enabled: bool,
    /// OCR JPEG quality (1-100) — env RUNLOG_OCR_QUALITY
    ocr_jpeg_quality: u8,
}

fn wake_ocr_worker(state: &SharedState) {
    if let Ok(sender) = state.ocr_tx.lock() { let _ = sender.try_send(OcrJob::WakeStartup); }
}


/// Copy one scan region out of a mapped (pitched) BGRA surface into a tightly
/// packed buffer. Per-row memcpy — no per-pixel work on the capture thread.
fn extract_region(
    data: &[u8],
    row_pitch: usize,
    w: usize,
    h: usize,
    def: &RegionDef,
) -> Option<RawImage> {
    let rect = def.pixel_box(w.try_into().ok()?, h.try_into().ok()?)?;
    let rw = (rect.right - rect.left) as usize;
    let rh = (rect.bottom - rect.top) as usize;
    let mut raw = Vec::with_capacity(rw * rh * 4);
    for y in rect.top..rect.bottom {
        let start = y as usize * row_pitch + rect.left as usize * 4;
        let end = start + rw * 4;
        if end > data.len() {
            return None;
        }
        raw.extend_from_slice(&data[start..end]);
    }
    Some(RawImage {
        raw,
        width: rw,
        height: rh,
        row_pitch: rw * 4,
    })
}

/// Copy a full mapped surface into a tightly packed buffer (pitch stripped).
fn extract_full(data: &[u8], row_pitch: usize, w: usize, h: usize) -> Option<RawImage> {
    let mut raw = Vec::with_capacity(w * h * 4);
    for y in 0..h {
        let start = y * row_pitch;
        let end = start + w * 4;
        if end > data.len() {
            return None;
        }
        raw.extend_from_slice(&data[start..end]);
    }
    Some(RawImage {
        raw,
        width: w,
        height: h,
        row_pitch: w * 4,
    })
}

/// Synchronous full-frame readback. Stalls the GPU pipeline briefly, so this
/// is reserved for explicit one-shot requests (screenshots, frame_now) that
/// fire on loading/stats screens — never on the periodic detection path.
fn read_frame_raw(frame: &mut Frame<'_>) -> Option<RawImage> {
    let image = read_texture_raw(unsafe { frame.as_raw_texture() });
    if image.is_none() {
        eprintln!("[recorder] One-shot frame readback failed");
    }
    image
}

fn read_texture_raw(texture: &ID3D11Texture2D) -> Option<RawImage> {
    let device: ID3D11Device = unsafe { texture.GetDevice() }.ok()?;
    let context = unsafe { device.GetImmediateContext() }.ok()?;
    let mut description = D3D11_TEXTURE2D_DESC::default();
    unsafe { texture.GetDesc(&mut description) };
    if !readback::supported_format(description.Format) {
        eprintln!("[recorder] Unsupported one-shot capture format={} (BGRA8 required)", description.Format.0);
        return None;
    }
    let staging_description = D3D11_TEXTURE2D_DESC {
        Width: description.Width, Height: description.Height, MipLevels: 1, ArraySize: 1,
        Format: description.Format, SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
        Usage: D3D11_USAGE_STAGING, BindFlags: 0, CPUAccessFlags: D3D11_CPU_ACCESS_READ.0 as u32,
        MiscFlags: 0,
    };
    let mut staging = None;
    unsafe { device.CreateTexture2D(&staging_description, None, Some(&mut staging)) }.ok()?;
    let staging = staging?;
    let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
    unsafe {
        context.CopyResource(&staging, texture);
        // Blocking exactly for this one-shot path also submits the copy. Keep
        // the resource alive until its bytes are copied and explicitly unmapped.
        if let Err(error) = context.Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped)) {
            eprintln!("[recorder] One-shot Map failed: {}", error);
            return None;
        }
    }
    let width = description.Width as usize;
    let height = description.Height as usize;
    let pitch = mapped.RowPitch as usize;
    let image = if !mapped.pData.is_null() && pitch >= width * 4 {
        pitch.checked_mul(height).and_then(|length| {
            let data = unsafe { std::slice::from_raw_parts(mapped.pData.cast::<u8>(), length) };
            extract_full(data, pitch, width, height)
        })
    } else { None };
    unsafe { context.Unmap(&staging, 0) };
    image
}

fn initial_detection_job(image: RawImage, scale: usize, definitions: &[RegionDef],
                         state: &str, killfeed: bool, captured_at: f64) -> OcrJob {
    let regions = definitions.iter().filter(|definition| region_needed(&definition.name, state, killfeed))
        .filter_map(|definition| extract_region(&image.raw, image.row_pitch, image.width, image.height,
                                               definition).map(|crop| (definition.name.clone(), crop)))
        .collect();
    OcrJob::Frames { scale, width: image.width as u32, height: image.height as u32,
                    full: Some(image), regions, captured_at, requested: false }
}

fn needs_seed_snapshot(previous: (u32, u32), current: (u32, u32), device_changed: bool) -> bool {
    previous.0 == 0 || previous != current || device_changed
}

/// BGRA → RGB with optional integer downscale, then JPEG encode.
/// Bounds are validated once up front so the row loops need no per-pixel checks.
fn bgra_to_jpeg(img: &RawImage, scale: usize, quality: u8) -> Option<Vec<u8>> {
    let scale = scale.max(1);
    let ow = img.width / scale;
    let oh = img.height / scale;
    if ow == 0 || oh == 0 {
        return None;
    }
    let last_row_start = (oh - 1) * scale * img.row_pitch;
    if img.row_pitch < img.width * 4 || last_row_start + img.width * 4 > img.raw.len() {
        eprintln!(
            "[recorder] Frame buffer too small: {}x{} pitch={} len={}",
            img.width,
            img.height,
            img.row_pitch,
            img.raw.len()
        );
        return None;
    }

    let mut rgb = vec![0u8; ow * oh * 3];
    for y in 0..oh {
        let src = &img.raw[y * scale * img.row_pitch..][..img.width * 4];
        let dst = &mut rgb[y * ow * 3..][..ow * 3];
        for x in 0..ow {
            let si = x * scale * 4; // BGRA
            let di = x * 3;
            dst[di] = src[si + 2]; // R
            dst[di + 1] = src[si + 1]; // G
            dst[di + 2] = src[si]; // B
        }
    }

    let mut jpeg_buf = Vec::with_capacity(JPEG_BUF_CAPACITY);
    let mut encoder = image::codecs::jpeg::JpegEncoder::new_with_quality(&mut jpeg_buf, quality);
    encoder
        .encode(&rgb, ow as u32, oh as u32, image::ExtendedColorType::Rgb8)
        .ok()?;
    Some(jpeg_buf)
}

fn encoder_dimensions(width: u32, height: u32, target_height: Option<u32>) -> (u32, u32) {
    let (output_width, output_height) = match target_height {
        Some(target) if target > 0 && target < height => {
            let output_height = (target & !1).max(2);
            (
                (u64::from(width) * u64::from(output_height) / u64::from(height)) as u32,
                output_height,
            )
        }
        _ => (width, height),
    };
    ((output_width + 1) & !1, (output_height + 1) & !1)
}

// ---------------------------------------------------------------------------
// Capture handler
// ---------------------------------------------------------------------------

struct Recorder {
    retiring_before_start: bool,
    state: Arc<SharedState>,
    encoder: Option<VideoEncoder>,
    recording_path: Option<String>,
    frame_count: u64,
    width: u32,
    height: u32,
    capture_device: Option<ID3D11Device>,
    recording_started_at: f64,
    recording_last_frame_at: f64,
    recording_capture_size: (u32, u32),
    recording_output_size: (u32, u32),
    recording_frame_duration: f64,
    recording_interrupted_reason: Option<String>,
    recording_interrupted_recoverable: bool,
    /// WGC callbacks observed while the current encoder is active.
    recording_captured_frames: u64,
    /// Frames intentionally shed because every retained GPU snapshot is still
    /// in use by Media Foundation.
    dropped_frames: u64,
    last_progress_emit: Instant,
    last_capture_diagnostic: Instant,
    /// Media Foundation drains/finalizes away from FrameArrived so OCR and
    /// capture can continue while the MP4 index is written.
    finalizers: Vec<std::thread::JoinHandle<()>>,
    /// Consecutive send_frame errors. Used to coalesce the error event so a
    /// persistently failing encoder cannot storm stdout at the frame rate from
    /// inside the capture callback (which would stall frame delivery).
    encode_errors: u64,
}

impl GraphicsCaptureApiHandler for Recorder {
    type Flags = Arc<SharedState>;
    type Error = Box<dyn std::error::Error + Send + Sync>;

    fn new(ctx: Context<Self::Flags>) -> Result<Self, Self::Error> {
        set_capture_thread_normal();
        Ok(Self {
            state: ctx.flags,
            retiring_before_start: false,
            encoder: None,
            recording_path: None,
            frame_count: 0,
            width: 0,
            height: 0,
            capture_device: None,
            recording_started_at: 0.0,
            recording_last_frame_at: 0.0,
            recording_capture_size: (0, 0),
            recording_output_size: (0, 0),
            recording_frame_duration: 0.0,
            recording_interrupted_reason: None,
            recording_interrupted_recoverable: false,
            recording_captured_frames: 0,
            dropped_frames: 0,
            last_progress_emit: Instant::now(),
            last_capture_diagnostic: Instant::now(),
            finalizers: Vec::new(),
            encode_errors: 0,
        })
    }

    fn on_frame_arrived(
        &mut self,
        frame: &mut Frame<'_>,
        capture_control: InternalCaptureControl,
    ) -> Result<(), Self::Error> {
        if self.retiring_before_start {
            return Ok(());
        }
        self.reap_finalizers();
        self.frame_count += 1;
        if self.frame_count <= 3 || self.last_capture_diagnostic.elapsed() >= Duration::from_secs(10) {
            eprintln!("[recorder] Capture callback: count={} size={}x{} readbacks={} snapshot_errors={}",
                      self.frame_count, frame.width(), frame.height(), self.state.readback_count.load(Ordering::Relaxed),
                      self.state.snapshot_errors.load(Ordering::Relaxed));
            self.last_capture_diagnostic = Instant::now();
        }

        if frame.width() == 0 || frame.height() == 0 {
            return Ok(());
        }
        let captured_at = frame.timestamp().Duration as f64 / 10_000_000.0;
        let device: ID3D11Device = unsafe { frame.as_raw_texture().GetDevice()? };
        let device_changed = self
            .capture_device
            .as_ref()
            .is_some_and(|previous| previous != &device);
        let first_frame = self.width == 0;
        let seed_snapshot = needs_seed_snapshot((self.width, self.height),
                                                (frame.width(), frame.height()), device_changed);
        if first_frame {
            let title = self.state.window_title.lock().unwrap().clone();
            emit(&Event::Ready {
                window: title,
                width: frame.width(),
                height: frame.height(),
                captured_at,
            });
        } else if seed_snapshot {
            emit(&Event::GeometryChanged {
                previous_width: self.width,
                previous_height: self.height,
                width: frame.width(),
                height: frame.height(),
                captured_at,
                device_changed,
            });
            if self.encoder.is_some() {
                let reason = if device_changed {
                    "Capture device changed"
                } else {
                    "Capture geometry changed"
                };
                self.interrupt_recording(reason.to_string(), true);
            }
        }
        self.capture_device = Some(device);
        self.width = frame.width();
        self.height = frame.height();

        if self.state.should_quit.load(Ordering::Acquire) {
            if let Some(encoder) = self.encoder.take() {
                self.finalize_recording(encoder);
            }
            self.join_finalizers();
            capture_control.stop();
            return Ok(());
        }

        let ocr_scale: usize = if self.width >= 3000 { 2 } else { 1 };

        match self.state.latest_gpu.publish(unsafe { frame.as_raw_texture() }, captured_at, !seed_snapshot) {
            Some(true) => wake_ocr_worker(&self.state),
            None => {
                let count = self.state.snapshot_errors.fetch_add(1, Ordering::Relaxed) + 1;
                if count == 1 || count % 300 == 0 { eprintln!("[recorder] Owned latest GPU snapshot failed ({})", count); }
            }
            _ => {}
        }
        if seed_snapshot {
            // An occluded/static window may deliver only this callback. Its
            // first/transition preview and OCR cannot wait for another callback.
            if let Some(image) = read_frame_raw(frame) {
                let state = self.state.detection_state.lock().unwrap().clone();
                self.queue_startup_job(initial_detection_job(image, ocr_scale, &self.state.regions,
                                                     &state, self.state.killfeed_enabled, captured_at));
                eprintln!("[recorder] Preview and OCR queued from capture seed callback (first={})", first_frame);
            } else {
                // The owned GPU copy may still be recoverable if the one-shot
                // staging allocation/read failed. Do not require another callback.
                self.state.force_readback.store(true, Ordering::Release);
                wake_ocr_worker(&self.state);
            }
        }

        // Start recording
        if self.state.should_record.load(Ordering::Acquire) && self.encoder.is_none()
            && recording_rate_ready(self.state.applied_capture_fps.load(Ordering::Acquire),
                                    self.state.record_fps.load(Ordering::Acquire)) {
            let path = self.state.record_path.lock().unwrap().take();
            let bitrate = self.state.record_bitrate.lock().unwrap().take();
            let encoder_type = self.state.record_encoder.lock().unwrap().take();
            let frame_rate = self.state.record_fps.load(Ordering::Acquire);
            let target_h = self.state.record_target_height.lock().unwrap().take();
            if let Some(path) = path {
                let br = bitrate.unwrap_or(30_000_000).clamp(1_000_000, 300_000_000);
                let sub_type = match encoder_type.as_deref() {
                    Some("h264") => VideoSettingsSubType::H264,
                    _ => VideoSettingsSubType::HEVC,
                };
                // Compute encode dims. If a target height is requested and is
                // smaller than the live capture, MF will downscale during encode
                // and we preserve aspect ratio (rounded to even pixels — the H.264
                // / HEVC encoders require even dimensions).
                let (out_w, out_h) = encoder_dimensions(self.width, self.height, target_h);

                match VideoEncoder::new(
                    VideoSettingsBuilder::new(out_w, out_h)
                        .input_size(self.width, self.height)
                        .sub_type(sub_type)
                        .bitrate(br)
                        .frame_rate(frame_rate),
                    AudioSettingsBuilder::default().disabled(true),
                    ContainerSettingsBuilder::default(),
                    &path,
                ) {
                    Ok(enc) => {
                        eprintln!("[recorder] Encoder created: capture={}x{} encode={}x{} {:?} {}bps {}fps",
                            self.width, self.height, out_w, out_h, sub_type, br, frame_rate);
                        self.encoder = Some(enc);
                        self.state.recording_active.store(true, Ordering::Release);
                        self.recording_path = Some(path.clone());
                        self.recording_started_at = captured_at;
                        self.recording_last_frame_at = captured_at;
                        self.recording_capture_size = (self.width, self.height);
                        self.recording_output_size = (out_w, out_h);
                        self.recording_frame_duration = 1.0 / f64::from(frame_rate);
                        self.recording_interrupted_reason = None;
                        self.recording_interrupted_recoverable = false;
                        self.state.encoded_frames.store(0, Ordering::Relaxed);
                        self.state.ocr_fast.store(false, Ordering::Relaxed);
                        self.recording_captured_frames = 0;
                        self.dropped_frames = 0;
                        self.encode_errors = 0;
                        self.last_progress_emit = Instant::now();
                    }
                    Err(e) => {
                        eprintln!("[recorder] ENCODER INIT FAILED: {} (capture={}x{} encode={}x{} {:?} {}bps {}fps)",
                            e, self.width, self.height, out_w, out_h, sub_type, br, frame_rate);
                        emit(&Event::RecordingFailed {
                            path,
                            message: format!("Encoder init failed: {}", e),
                        });
                        self.state.should_record.store(false, Ordering::Release);
                    }
                }
            }
        }

        // Stop recording
        if !self.state.should_record.load(Ordering::Acquire) && self.encoder.is_some() {
            if let Some(encoder) = self.encoder.take() {
                let total = self.state.encoded_frames.load(Ordering::Relaxed);
                eprintln!(
                    "[recorder] Finalizing encoder asynchronously — {} frames submitted",
                    total
                );
                self.finalize_recording(encoder);
            }
        }

        // Encode video frame (zero-copy GPU path)
        if self.encoder.is_some() {
            self.recording_captured_frames += 1;
        }
        let mut encode_failure = None;
        if let Some(ref mut encoder) = self.encoder {
            let frames_before = self.state.encoded_frames.load(Ordering::Relaxed);
            match encoder.send_frame(frame) {
                Ok(_) => {
                    self.encode_errors = 0;
                    let n = self.state.encoded_frames.fetch_add(1, Ordering::Relaxed) + 1;
                    self.recording_last_frame_at = captured_at;
                    if n == 1 {
                        emit(&Event::RecordingStarted {
                            path: self.recording_path.clone().unwrap_or_default(),
                            started_at: self.recording_started_at,
                            width: self.recording_capture_size.0,
                            height: self.recording_capture_size.1,
                            output_width: self.recording_output_size.0,
                            output_height: self.recording_output_size.1,
                        });
                    }
                    if n <= 3 || n % 300 == 0 {
                        eprintln!(
                            "[recorder] Frame {} encoded OK ({}x{})",
                            n,
                            frame.width(),
                            frame.height()
                        );
                    }
                }
                Err(VideoEncoderError::FrameBackpressure) => {
                    self.dropped_frames += 1;
                    if self.dropped_frames == 1 || self.dropped_frames % 300 == 0 {
                        eprintln!(
                            "[recorder] Encoder backpressure — {} frame(s) dropped without blocking WGC",
                            self.dropped_frames
                        );
                    }
                }
                Err(e) => {
                    encode_failure = Some(e.to_string());
                    self.encode_errors += 1;
                    if frames_before < 5 {
                        eprintln!(
                            "[recorder] send_frame FAILED at frame {}: {}",
                            frames_before, e
                        );
                    }
                    // Coalesce: surface only the FIRST error of a failure run to
                    // Python (plus a throttled stderr heartbeat). Emitting on
                    // every frame would flood stdout from the capture hot path at
                    // the frame rate while the encoder is already broken.
                    if self.encode_errors == 1 {
                        emit(&Event::Error {
                            message: format!("Encode error: {}", e),
                        });
                    } else if self.encode_errors % 300 == 0 {
                        eprintln!(
                            "[recorder] send_frame still failing after {} consecutive frames: {}",
                            self.encode_errors, e
                        );
                    }
                }
            }
        }
        if let Some(reason) = encode_failure {
            if self.state.encoded_frames.load(Ordering::Relaxed) == 0 {
                emit(&Event::RecordingFailed {
                    path: self.recording_path.clone().unwrap_or_default(),
                    message: reason.clone(),
                });
            }
            self.interrupt_recording(reason, false);
        }
        if self.encoder.is_some() {
            self.emit_recording_progress_if_due();
        }


        Ok(())
    }

    fn on_closed(&mut self) -> Result<(), Self::Error> {
        if let Some(encoder) = self.encoder.take() {
            self.finalize_recording(encoder);
        }
        self.join_finalizers();
        Ok(())
    }
}

impl Recorder {
    fn interrupt_recording(&mut self, reason: String, recoverable: bool) {
        self.state.should_record.store(false, Ordering::Release);
        self.recording_interrupted_reason = Some(reason.clone());
        self.recording_interrupted_recoverable = recoverable;
        if self.state.encoded_frames.load(Ordering::Relaxed) > 0 {
            emit(&Event::RecordingInterrupted {
                path: self.recording_path.clone().unwrap_or_default(),
                reason,
                recoverable,
            });
        }
        if let Some(encoder) = self.encoder.take() {
            self.finalize_recording(encoder);
        }
    }

    fn encoded_duration(&self) -> f64 {
        if self.state.encoded_frames.load(Ordering::Relaxed) == 0 {
            return 0.0;
        }
        (self.recording_last_frame_at - self.recording_started_at).max(0.0)
            + self.recording_frame_duration
    }

    fn emit_recording_progress_if_due(&mut self) {
        if self.last_progress_emit.elapsed() < Duration::from_secs(1) {
            return;
        }
        let duration = self.encoded_duration();
        let submitted_frames = self.state.encoded_frames.load(Ordering::Relaxed);
        let capture_fps = if duration > 0.0 {
            self.recording_captured_frames as f64 / duration
        } else {
            0.0
        };
        let submitted_fps = if duration > 0.0 {
            submitted_frames as f64 / duration
        } else {
            0.0
        };
        emit(&Event::RecordingProgress {
            path: self.recording_path.clone().unwrap_or_default(),
            duration,
            captured_frames: self.recording_captured_frames,
            submitted_frames,
            dropped_frames: self.dropped_frames,
            capture_fps,
            submitted_fps,
        });
        self.last_progress_emit = Instant::now();
    }

    fn finalize_recording(&mut self, encoder: VideoEncoder) {
        self.state.recording_active.store(false, Ordering::Release);
        let duration = self.encoded_duration();
        let started_at = self.recording_started_at;
        let (width, height) = self.recording_capture_size;
        let (output_width, output_height) = self.recording_output_size;
        let interrupted_reason = self.recording_interrupted_reason.take();
        let recoverable = self.recording_interrupted_recoverable;
        let frames = self.state.encoded_frames.load(Ordering::Relaxed);
        let path = self.recording_path.take().unwrap_or_default();
        let captured_frames = self.recording_captured_frames;
        let dropped_frames = self.dropped_frames;
        self.recording_captured_frames = 0;
        self.dropped_frames = 0;
        self.state.encoded_frames.store(0, Ordering::Relaxed);

        self.finalizers.push(std::thread::spawn(move || {
            let result = encoder.finish();
            let (finalized, error) = match result {
                Ok(()) => {
                    eprintln!("[recorder] Encoder finished OK");
                    (true, None)
                }
                Err(e) => {
                    eprintln!("[recorder] Encoder finish FAILED: {}", e);
                    (false, Some(e.to_string()))
                }
            };
            emit(&Event::RecordingStopped {
                path,
                duration,
                frames,
                captured_frames,
                dropped_frames,
                finalized,
                error,
                started_at,
                width,
                height,
                output_width,
                output_height,
                interrupted_reason,
                recoverable,
            });
        }));
    }

    fn reap_finalizers(&mut self) {
        let mut i = 0;
        while i < self.finalizers.len() {
            if self.finalizers[i].is_finished() {
                let handle = self.finalizers.swap_remove(i);
                let _ = handle.join();
            } else {
                i += 1;
            }
        }
    }

    fn join_finalizers(&mut self) {
        for handle in self.finalizers.drain(..) {
            let _ = handle.join();
        }
    }

    fn shutdown(&mut self) {
        self.state.should_record.store(false, Ordering::Release);
        if let Some(encoder) = self.encoder.take() {
            self.finalize_recording(encoder);
        }
        self.join_finalizers();
    }

    /// Called from the capture control thread after an IPC stop request. This
    /// is deliberately separate from FrameArrived: menus and minimized games
    /// may not present another frame, but their MP4 still must be finalized.
    fn stop_recording_if_active(&mut self) {
        if let Some(encoder) = self.encoder.take() {
            let total = self.state.encoded_frames.load(Ordering::Relaxed);
            eprintln!(
                "[recorder] Stop serviced outside FrameArrived — {} frames submitted",
                total
            );
            self.finalize_recording(encoder);
        } else {
            self.state.recording_active.store(false, Ordering::Release);
        }
    }

    fn queue_startup_job(&self, job: OcrJob) {
        if let Ok(sender) = self.state.ocr_tx.lock() {
            publish_startup_job(&self.state.startup_job, &sender, job);
        }
    }

}

// ---------------------------------------------------------------------------
// Window finder
// ---------------------------------------------------------------------------

fn window_matches_profile(process_name: &str, title: &str, profile: &CaptureProfile) -> bool {
    let process = process_name.to_lowercase();
    let title = title.to_lowercase();
    if profile.process_names.iter().any(|candidate| {
        let candidate = candidate.to_lowercase();
        process.strip_suffix(".exe").unwrap_or(&process)
            == candidate.strip_suffix(".exe").unwrap_or(&candidate)
    }) {
        return true;
    }
    process.is_empty()
        && profile
            .window_titles
            .iter()
            .any(|candidate| title == candidate.to_lowercase())
}

fn find_marathon_window(profile: &CaptureProfile) -> Option<Window> {
    let mut process_names = std::collections::HashMap::new();
    Window::enumerate().ok()?.into_iter().find(|window| {
        let process_id = window.process_id().unwrap_or(0);
        let process = process_names
            .entry(process_id)
            .or_insert_with(|| window_process_name(window).unwrap_or_default());
        window_matches_profile(process, &window.title().unwrap_or_default(), profile)
    })
}

fn window_process_name(window: &Window) -> Option<String> {
    use windows::core::{Owned, PWSTR};
    use windows::Win32::System::Threading::{
        OpenProcess, QueryFullProcessImageNameW, PROCESS_NAME_WIN32,
        PROCESS_QUERY_LIMITED_INFORMATION,
    };
    let process = unsafe {
        OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION,
            false,
            window.process_id().ok()?,
        )
    }
    .ok()?;
    let process = unsafe { Owned::new(process) };
    let mut name = vec![0u16; 32768];
    let mut length = name.len() as u32;
    unsafe {
        QueryFullProcessImageNameW(
            *process,
            PROCESS_NAME_WIN32,
            PWSTR(name.as_mut_ptr()),
            &mut length,
        )
    }
    .ok()?;
    let path = String::from_utf16(&name[..length as usize]).ok()?;
    Some(path.rsplit(['\\', '/']).next()?.to_string())
}

// ---------------------------------------------------------------------------
// Main
// ---------------------------------------------------------------------------

/// Keep the recorder below the game's normal-priority work while leaving power
/// throttling disabled so capture latency remains stable. BELOW_NORMAL still
/// uses all idle CPU capacity; it simply yields first when the game needs it.
fn configure_process_priority() {
    use std::ffi::c_void;

    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentProcess() -> *mut c_void;
        fn SetPriorityClass(hProcess: *mut c_void, dwPriorityClass: u32) -> i32;
        fn SetProcessInformation(
            hProcess: *mut c_void,
            class: u32,
            info: *const c_void,
            size: u32,
        ) -> i32;
    }

    const BELOW_NORMAL_PRIORITY_CLASS: u32 = 0x00004000;
    const PROCESS_POWER_THROTTLING: u32 = 4;

    #[repr(C)]
    struct ProcessPowerThrottlingState {
        version: u32,
        control_mask: u32,
        state_mask: u32,
    }

    unsafe {
        let process = GetCurrentProcess();

        if SetPriorityClass(process, BELOW_NORMAL_PRIORITY_CLASS) != 0 {
            eprintln!("[recorder] Process priority: BELOW_NORMAL");
        }

        let throttle = ProcessPowerThrottlingState {
            version: 1,
            control_mask: 0x1,
            state_mask: 0,
        };
        let size = std::mem::size_of::<ProcessPowerThrottlingState>() as u32;
        if SetProcessInformation(
            process,
            PROCESS_POWER_THROTTLING,
            &throttle as *const _ as *const c_void,
            size,
        ) != 0
        {
            eprintln!("[recorder] Power throttling: DISABLED");
        }
    }
}

/// Drop the OCR/encode worker below normal priority — its JPEG bursts must
/// never preempt the game, the capture callback, or the video encoder.
fn set_ocr_thread_priority() {
    use std::ffi::c_void;

    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentThread() -> *mut c_void;
        fn SetThreadPriority(hThread: *mut c_void, nPriority: i32) -> i32;
    }

    const THREAD_PRIORITY_BELOW_NORMAL: i32 = -1;

    unsafe {
        if SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_BELOW_NORMAL) != 0 {
            eprintln!("[recorder] OCR thread priority: BELOW_NORMAL");
        }
    }
}

/// Keep the WGC message pump at normal thread priority within the recorder's
/// below-normal process class. Raising it above normal can preempt the game on
/// a saturated performance core; the bounded capture cadence already provides
/// enough headroom for timely frame delivery.
fn set_capture_thread_normal() {
    use std::ffi::c_void;

    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentThread() -> *mut c_void;
        fn SetThreadPriority(hThread: *mut c_void, nPriority: i32) -> i32;
    }

    const THREAD_PRIORITY_NORMAL: i32 = 0;

    unsafe {
        if SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_NORMAL) != 0 {
            eprintln!("[recorder] Capture/pump thread priority: NORMAL");
        }
    }
}

fn process_ocr_job(job: OcrJob, quality: u8, seq: &mut u64) {
    use base64::Engine;
    match job {
        OcrJob::WakeStartup => return,
        OcrJob::Frames {
            scale,
            full,
            regions,
            captured_at,
            requested,
            width,
            height,
        } => {
            if !regions.is_empty() {
                let mut hud = String::new();
                let mut lobby = String::new();
                let mut crew = String::new();
                let mut deploy = String::new();
                let mut endgame = String::new();
                let mut killfeed = String::new();
                for (name, img) in &regions {
                    if let Some(jpeg) = bgra_to_jpeg(img, scale, quality) {
                        let b64 = base64::engine::general_purpose::STANDARD.encode(&jpeg);
                        match name.as_str() {
                            "hud" => hud = b64,
                            "lobby" => lobby = b64,
                            "crew" => crew = b64,
                            "deploy" => deploy = b64,
                            "endgame" => endgame = b64,
                            "killfeed" => killfeed = b64,
                            _ => {}
                        }
                    }
                }
                if !(lobby.is_empty() && deploy.is_empty() && endgame.is_empty()) {
                    *seq += 1;
                    emit(&Event::Regions {
                        seq: *seq,
                        captured_at,
                        width,
                        height,
                        hud,
                        lobby,
                        crew,
                        deploy,
                        endgame,
                        killfeed,
                    });
                }
            }
            if let Some(img) = full {
                if let Some(jpeg) = bgra_to_jpeg(&img, scale, quality) {
                    let b64 = base64::engine::general_purpose::STANDARD.encode(&jpeg);
                    emit(&Event::Frame {
                        jpeg_base64: b64,
                        full_resolution: scale == 1,
                        requested,
                        captured_at,
                        width: img.width as u32 / scale as u32,
                        height: img.height as u32 / scale as u32,
                    });
                }
            }
        }
        OcrJob::SaveScreenshot { path, image, captured_at } => {
            match bgra_to_jpeg(&image, 1, SCREENSHOT_JPEG_QUALITY) {
                Some(jpeg) => match std::fs::write(&path, &jpeg) {
                    Ok(_) => emit(&Event::ScreenshotSaved { path, captured_at,
                                  width: image.width as u32, height: image.height as u32 }),
                    Err(e) => emit(&Event::Error {
                        message: format!("Screenshot save failed: {}", e),
                    }),
                },
                None => emit(&Event::Error {
                    message: "Screenshot encode failed".into(),
                }),
            }
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum DeliveryMode { Adaptive, Fixed, System }

impl DeliveryMode {
    fn report(self, applied: u32) {
        let mode = match self {
            Self::Adaptive => "adaptive",
            Self::Fixed => "fixed",
            Self::System => "system",
        };
        let fps = (self != Self::System).then_some(applied);
        emit(&Event::CaptureRate { fps, mode });
        eprintln!("[recorder] WGC delivery cap: {:?} fps ({})", fps, mode);
    }

    fn target(self, configured: u32, native: Option<u32>, applied: u32) -> Option<u32> {
        match self {
            Self::System => None,
            // On a driver that rejects live changes, keep its recording-safe
            // session between runs. Reopen only if native video needs a new rate.
            Self::Fixed => native.filter(|fps| *fps != applied),
            Self::Adaptive => Some(native.unwrap_or(configured.min(5))).filter(|fps| *fps != applied),
        }
    }
}

fn recording_rate_ready(applied: u32, requested: u32) -> bool {
    applied == 0 || applied == requested
}

#[derive(Default)]
struct FirstFrameRetry {
    generation: Option<u64>,
    deadline: Option<Instant>,
}

impl FirstFrameRetry {
    fn due(&mut self, generation: u64, now: Instant) -> bool {
        if self.generation != Some(generation) {
            self.generation = Some(generation);
            self.deadline = Some(now + Duration::from_millis(500));
        }
        if self.deadline.is_some_and(|deadline| now >= deadline) {
            self.deadline = None;
            return true;
        }
        false
    }
}

fn delivery_interval(fps: u32) -> Duration {
    Duration::from_micros(1_000_000 / u64::from(fps))
}

// Apply commands immediately to the same bounded state used during capture.
// A startup request stays armed until a window appears or a later stop cancels it.
fn start_command_reader(ipc_state: Arc<SharedState>) -> mpsc::Receiver<()> {
    let (shutdown_tx, shutdown_rx) = mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let stdin = io::stdin();
        for line in stdin.lock().lines() {
            let line = match line {
                Ok(l) => l,
                Err(_) => break,
            };
            if line.trim().is_empty() {
                continue;
            }
            match serde_json::from_str::<Command>(&line) {
                Ok(Command::Start {
                    path,
                    bitrate,
                    encoder,
                    fps,
                    target_height,
                }) => {
                    *ipc_state.record_path.lock().unwrap() = Some(path);
                    *ipc_state.record_bitrate.lock().unwrap() = bitrate;
                    *ipc_state.record_encoder.lock().unwrap() = encoder;
                    ipc_state.record_fps.store(fps.unwrap_or(60).clamp(1, 240), Ordering::Release);
                    *ipc_state.record_target_height.lock().unwrap() = target_height;
                    ipc_state.start_generation.fetch_add(1, Ordering::Release);
                    ipc_state.should_record.store(true, Ordering::Release);
                }
                Ok(Command::Stop) => {
                    ipc_state.should_record.store(false, Ordering::Release);
                }
                Ok(Command::Screenshot { path }) => {
                    *ipc_state.screenshot_path.lock().unwrap() = Some(path);
                    wake_ocr_worker(&ipc_state);
                }
                Ok(Command::FrameNow) => {
                    ipc_state.frame_now.store(true, Ordering::Release);
                    wake_ocr_worker(&ipc_state);
                }
                Ok(Command::OcrFast { enabled }) => {
                    if ipc_state.ocr_fast.swap(enabled, Ordering::AcqRel) != enabled {
                        ipc_state.force_readback.store(true, Ordering::Release);
                        wake_ocr_worker(&ipc_state);
                    }
                    eprintln!(
                        "[recorder] OCR fast mode: {}",
                        if enabled { "ON" } else { "OFF" }
                    );
                }
                Ok(Command::DetectionState { state }) => {
                    let changed = {
                        let mut previous = ipc_state.detection_state.lock().unwrap();
                        if *previous != state { *previous = state; true } else { false }
                    };
                    if changed {
                        ipc_state.force_readback.store(true, Ordering::Release);
                        wake_ocr_worker(&ipc_state);
                    }
                }
                Ok(Command::ExternalRecording { enabled }) => {
                    ipc_state
                        .external_recording
                        .store(enabled, Ordering::Release);
                    eprintln!(
                        "[recorder] External recording mode: {}",
                        if enabled { "ON" } else { "OFF" }
                    );
                }
                Ok(Command::Quit) => {
                    ipc_state.should_quit.store(true, Ordering::Release);
                    break;
                }
                Err(e) => {
                    eprintln!("[recorder] Bad command: {}: {}", line, e);
                }
            }
        }
        ipc_state.should_quit.store(true, Ordering::Release);
        let _ = shutdown_tx.try_send(());
        wake_ocr_worker(&ipc_state);
    });
    shutdown_rx
}

fn main() {
    eprintln!("[recorder] runlog-recorder starting...");

    configure_process_priority();

    let profile_json = std::env::var("RUNLOG_GAME_PROFILE")
        .unwrap_or_else(|_| include_str!("../../app/profiles/marathon.json").to_owned());
    let profile: CaptureProfile = match serde_json::from_str(&profile_json) {
        Ok(profile) => profile,
        Err(error) => {
            emit(&Event::Error {
                message: format!("Invalid capture profile: {}", error),
            });
            return;
        }
    };
    let ocr_interval_cfg: u64 = std::env::var("RUNLOG_OCR_INTERVAL_MS")
        .ok()
        .and_then(|s| s.parse().ok())
        .map(|n: u64| n.clamp(100, 5000))
        .unwrap_or(OCR_INTERVAL_MS);
    let ocr_jpeg_quality: u8 = std::env::var("RUNLOG_OCR_QUALITY")
        .ok()
        .and_then(|s| s.parse().ok())
        .map(|n: u8| n.clamp(30, 100))
        .unwrap_or(JPEG_QUALITY);
    eprintln!(
        "[recorder] OCR config: interval={}ms, jpeg_quality={}",
        ocr_interval_cfg, ocr_jpeg_quality
    );

    // Cap WGC delivery rate so we don't capture/encode more frames than we keep.
    // Without this, a 90fps game produces 90 captures/sec even though we only
    // write a 60fps file — wasted GPU work that competes with the game.
    let capture_fps: u32 = std::env::var("RUNLOG_CAPTURE_FPS")
        .ok()
        .and_then(|s| s.parse().ok())
        .map(|n: u32| n.clamp(2, 240))
        .unwrap_or(60);

    // Bounded: two jobs of headroom. In normal operation the worker drains in
    // milliseconds so this is never near full; it only fills if the Python
    // reader stalls, at which point queue_job sheds stale jobs (try_send).
    let (ocr_tx, ocr_rx) = mpsc::sync_channel::<OcrJob>(2);

    let state = Arc::new(SharedState {
        window_title: Mutex::new(String::new()),
        should_record: AtomicBool::new(false),
        recording_active: AtomicBool::new(false),
        start_generation: AtomicU64::new(0),
        record_path: Mutex::new(None),
        record_bitrate: Mutex::new(None),
        record_encoder: Mutex::new(None),
        record_fps: AtomicU32::new(capture_fps),
        applied_capture_fps: AtomicU32::new(u32::MAX),
        record_target_height: Mutex::new(None),
        should_quit: AtomicBool::new(false),
        screenshot_path: Mutex::new(None),
        encoded_frames: AtomicU64::new(0),
        ocr_fast: AtomicBool::new(false),
        external_recording: AtomicBool::new(false),
        frame_now: AtomicBool::new(false),
        ocr_tx: Mutex::new(ocr_tx),
        startup_job: Mutex::new(None),
        latest_gpu: LatestFrame::new(),
        force_readback: AtomicBool::new(false),
        readback_count: AtomicU64::new(0),
        snapshot_errors: AtomicU64::new(0),
        ocr_interval_cfg,
        regions: profile
            .regions
            .iter()
            .map(|(name, box_)| RegionDef {
                name: name.clone(),
                x1: box_[0],
                y1: box_[1],
                x2: box_[2],
                y2: box_[3],
            })
            .collect(),
        detection_state: Mutex::new("lobby".to_owned()),
        killfeed_enabled: std::env::var("RUNLOG_KILLFEED").as_deref() != Ok("0"),
        ocr_jpeg_quality,
    });

    let shutdown = start_command_reader(Arc::clone(&state));
    eprintln!("[recorder] Looking for Marathon window...");
    let window = loop {
        if state.should_quit.load(Ordering::Acquire) { return; }
        if let Some(window) = find_marathon_window(&profile) { break window; }
        // Wake immediately on quit or loss of the parent's stdin pipe.
        match shutdown.recv_timeout(Duration::from_secs(2)) {
            Err(mpsc::RecvTimeoutError::Timeout) => continue,
            _ => return,
        }
    };
    let title = window.title().unwrap_or_else(|_| "Marathon".into());
    eprintln!("[recorder] Found window: {}", title);
    *state.window_title.lock().unwrap() = title;

    // The worker owns staging/Map/CPU/JPEG work. WGC callbacks only coalesce
    // GPU-local latest pixels; a final callback never needs a later callback.
    let ocr_state = Arc::clone(&state);
    std::thread::spawn(move || {
        set_ocr_thread_priority();
        let mut seq = 0;
        let mut deferred = None;
        let mut pump = ReadbackPump::new(Instant::now());
        loop {
            if ocr_state.should_quit.load(Ordering::Acquire) { return; }
            let fast = ocr_state.ocr_fast.load(Ordering::Relaxed);
            let interval = Duration::from_millis(if fast { 200 } else { ocr_state.ocr_interval_cfg });
            let recording = ocr_state.recording_active.load(Ordering::Relaxed) ||
                ocr_state.external_recording.load(Ordering::Relaxed);
            let every = if recording { FULL_FRAME_EVERY_RECORD_TICKS } else { FULL_FRAME_EVERY_MENU_TICKS };
            pump.preview_cadence(interval, if fast { 1 } else { every });
            let startup = ocr_state.startup_job.lock().unwrap().take();
            if let Some(job) = startup {
                if let OcrJob::Frames { captured_at, .. } = &job {
                    pump.observe_seed(*captured_at, Instant::now(), interval);
                    ocr_state.latest_gpu.acknowledge(*captured_at);
                }
                process_ocr_job(job, ocr_state.ocr_jpeg_quality, &mut seq);
                continue;
            }
            if let Some(output) = pump.poll(Instant::now()) {
                ocr_state.readback_count.store(pump.completed, Ordering::Relaxed);
                process_ocr_job(output.frame, ocr_state.ocr_jpeg_quality, &mut seq);
                if let Some(screenshot) = output.screenshot { process_ocr_job(screenshot, ocr_state.ocr_jpeg_quality, &mut seq); }
                continue;
            }
            if let Some(error) = pump.error.take() { emit(&Event::Error { message: error }); }
            let requested = pump.has_retry() || ocr_state.frame_now.load(Ordering::Acquire) ||
                ocr_state.force_readback.load(Ordering::Acquire) || ocr_state.screenshot_path.lock().unwrap().is_some();
            let now = Instant::now();
            if pump.due(&ocr_state.latest_gpu, now, requested) {
                let mut request = pump.take_retry();
                request.requested |= ocr_state.frame_now.swap(false, Ordering::AcqRel);
                request.force |= ocr_state.force_readback.swap(false, Ordering::AcqRel);
                let screenshot = ocr_state.screenshot_path.lock().unwrap().take();
                if screenshot.is_some() { request.screenshot = screenshot; }
                let full = pump.wants_full(fast, every) || pump.full_due(&ocr_state.latest_gpu, now);
                let detection = ocr_state.detection_state.lock().unwrap().clone();
                let regions = ocr_state.regions.iter().filter(|region|
                    region_needed(&region.name, &detection, ocr_state.killfeed_enabled));
                if let Err(request) = pump.submit(&ocr_state.latest_gpu, request, full, now, interval, regions) { pump.requeue(request); }
                continue;
            }
            let wait = pump.wait(&ocr_state.latest_gpu, now, requested);
            match receive_ocr_job_timed(&ocr_state.startup_job, &ocr_rx, &mut deferred, wait) {
                Ok(job) => {
                    if let OcrJob::Frames { captured_at, .. } = &job {
                        pump.observe_seed(*captured_at, Instant::now(), interval);
                        ocr_state.latest_gpu.acknowledge(*captured_at);
                    }
                    process_ocr_job(job, ocr_state.ocr_jpeg_quality, &mut seq);
                }
                Err(mpsc::RecvTimeoutError::Timeout) => {}
                Err(mpsc::RecvTimeoutError::Disconnected) => return,
            }
        }
    });

    // Start capture on its own controlled thread. Keeping the control handle
    // lets stdin `quit` stop WGC and finalize the MP4 even if Marathon is not
    // currently presenting frames.
    use windows_capture::graphics_capture_api::GraphicsCaptureApi;
    let cursor = if GraphicsCaptureApi::is_cursor_settings_supported().unwrap_or(false) {
        CursorCaptureSettings::WithoutCursor
    } else { CursorCaptureSettings::Default };
    let border = if GraphicsCaptureApi::is_border_settings_supported().unwrap_or(false) {
        DrawBorderSettings::WithoutBorder
    } else { DrawBorderSettings::Default };
    let mut mode = if GraphicsCaptureApi::is_minimum_update_interval_supported().unwrap_or(false) {
        DeliveryMode::Adaptive
    } else { DeliveryMode::System };
    let mut applied = if mode == DeliveryMode::System { 0 } else { capture_fps };
    let native_rate = || state.should_record.load(Ordering::Acquire)
        .then(|| state.record_fps.load(Ordering::Acquire));

    let mut first_frame_retry = FirstFrameRetry::default();
    while !state.should_quit.load(Ordering::Acquire) {
        let interval = if mode == DeliveryMode::System { MinimumUpdateIntervalSettings::Default }
            else { MinimumUpdateIntervalSettings::Custom(delivery_interval(applied)) };
        let settings = Settings::new(window, cursor, border, SecondaryWindowSettings::Default,
            interval, DirtyRegionSettings::Default, ColorFormat::Bgra8, Arc::clone(&state));
        state.applied_capture_fps.store(applied, Ordering::Release);
        let control = match Recorder::start_free_threaded(settings) {
            Ok(control) => control,
            Err(error) => {
                emit(&Event::Error { message: format!("Capture failed: {error}") });
                break;
            }
        };
        mode.report(applied);
        let halt = control.halt_handle();
        let callback = control.callback();
        let mut reopen = None;
        while !state.should_quit.load(Ordering::Acquire) && !halt.load(Ordering::Relaxed) {
            if state.recording_active.load(Ordering::Acquire) && native_rate().is_none() {
                callback.lock().stop_recording_if_active();
            }
            if mode.target(capture_fps, native_rate(), applied).is_some() {
                // Serialize only the decision with encoder startup. Never hold
                // its callback lock across a call into the running WGC session.
                let recorder = callback.lock();
                let desired = mode.target(capture_fps, native_rate(), applied);
                if let Some(fps) = desired.filter(|_| recorder.encoder.is_none()) {
                    state.applied_capture_fps.store(u32::MAX, Ordering::Release);
                    drop(recorder);
                    if mode == DeliveryMode::Adaptive {
                        match control.set_minimum_update_interval(delivery_interval(fps)) {
                            Ok(()) => {
                                applied = fps;
                                state.applied_capture_fps.store(fps, Ordering::Release);
                                mode.report(fps);
                            }
                            Err(error) => {
                                // The live property may have partially applied. A
                                // fresh session sets the native rate before StartCapture.
                                eprintln!("[recorder] WGC live interval change failed ({error}); reopening with fixed delivery");
                                mode = DeliveryMode::Fixed;
                                reopen = Some(native_rate().unwrap_or(capture_fps));
                                break;
                            }
                        }
                    } else {
                        reopen = Some(fps);
                        break;
                    }
                }
            }
            // WGC may deliver only one frame of a static loading screen.
            // Changing its cadence after OCR recognizes that frame does not
            // guarantee a second callback. Reopen the same window once to
            // obtain a fresh first frame, without backdating the video.
            if native_rate().is_some_and(|fps| recording_rate_ready(applied, fps))
                && !state.recording_active.load(Ordering::Acquire) {
                let generation = state.start_generation.load(Ordering::Acquire);
                if first_frame_retry.due(generation, Instant::now()) {
                    let mut recorder = callback.lock();
                    if state.should_record.load(Ordering::Acquire) && recorder.encoder.is_none()
                        && state.start_generation.load(Ordering::Acquire) == generation
                        && state.record_path.lock().unwrap().is_some() {
                        // Prevent a late callback from consuming the pending
                        // request after we unlock this session to stop it.
                        recorder.retiring_before_start = true;
                        eprintln!("[recorder] Waiting for first recording frame; refreshing private window capture");
                        reopen = Some(applied);
                        break;
                    }
                }
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        if state.should_quit.load(Ordering::Acquire) {
            callback.lock().shutdown();
        } else if let Some(fps) = reopen {
            // An old segment may still be writing the MP4 index.
            callback.lock().join_finalizers();
            if let Err(error) = control.stop() {
                emit(&Event::Error { message: format!("Could not restart capture: {error}") });
                break;
            }
            applied = fps;
            continue;
        } else {
            if let Err(error) = control.wait() {
                emit(&Event::Error { message: format!("Capture stopped: {error}") });
            }
            break;
        }
        if let Err(error) = control.stop() {
            eprintln!("[recorder] Capture stop error: {error}");
        }
        break;
    }
}

#[cfg(test)]
mod recovery_tests {
    #[test]
    fn static_start_retry_is_bounded_per_request_and_rearms_for_the_next_match() {
        use super::{Duration, FirstFrameRetry, Instant};
        let now = Instant::now();
        let mut retry = FirstFrameRetry::default();
        assert!(!retry.due(1, now));
        assert!(!retry.due(1, now + Duration::from_millis(499)));
        assert!(retry.due(1, now + Duration::from_millis(500)));
        assert!(!retry.due(1, now + Duration::from_secs(10)));
        assert!(!retry.due(2, now + Duration::from_secs(11)));
        assert!(retry.due(2, now + Duration::from_secs(12)));
    }

    #[test]
    fn delivery_cap_tracks_native_segments_and_does_not_gate_uncapped_windows() {
        use super::{DeliveryMode::*, recording_rate_ready};
        // Lobby, external NVENC, and a stopped/failed native segment all have
        // no WGC video request. A resumed segment carries the encoder's FPS.
        assert_eq!(Adaptive.target(60, None, 60), Some(5));
        assert_eq!(Adaptive.target(60, None, 5), None);
        assert_eq!(Adaptive.target(60, Some(30), 5), Some(30));
        assert_eq!(Adaptive.target(60, Some(30), 30), None);
        assert_eq!(Adaptive.target(60, None, 30), Some(5));
        assert_eq!(Adaptive.target(60, Some(60), 5), Some(60));
        assert_eq!(Adaptive.target(2, None, 2), None);
        assert_eq!(Fixed.target(60, None, 60), None);
        assert_eq!(Fixed.target(60, Some(30), 60), Some(30));
        assert_eq!(System.target(60, Some(30), 0), None);
        assert!(!recording_rate_ready(5, 60));
        assert!(!recording_rate_ready(u32::MAX, 60));
        assert!(recording_rate_ready(60, 60));
        assert!(recording_rate_ready(0, 60));
    }
    use super::{encoder_dimensions, window_matches_profile, CaptureProfile, RegionDef,
                RawImage, OcrJob, bgra_to_jpeg, initial_detection_job, read_texture_raw,
                publish_startup_job, receive_ocr_job, receive_ocr_job_timed, prioritize_startup_job, needs_seed_snapshot};
    use std::sync::{mpsc, Arc, Barrier, Mutex};
    use std::time::Duration;
    use windows::Win32::Foundation::HMODULE;
    use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_HARDWARE, D3D_FEATURE_LEVEL_11_0};
    use windows::Win32::Graphics::Direct3D11::*;
    use windows::Win32::Graphics::Dxgi::Common::{DXGI_FORMAT, DXGI_FORMAT_B8G8R8A8_UNORM,
                                               DXGI_SAMPLE_DESC};

    fn staging_test_device() -> ID3D11Device {
        let mut device = None;
        unsafe {
            D3D11CreateDevice(None, D3D_DRIVER_TYPE_HARDWARE, HMODULE::default(),
                             D3D11_CREATE_DEVICE_BGRA_SUPPORT, Some(&[D3D_FEATURE_LEVEL_11_0]),
                             D3D11_SDK_VERSION, Some(&mut device), None, None).unwrap();
        }
        device.unwrap()
    }

    fn staging_test_texture(device: &ID3D11Device, width: u32, height: u32,
                            format: DXGI_FORMAT) -> ID3D11Texture2D {
        let pixels = [17u8, 31, 223, 255].repeat((width * height) as usize);
        let description = D3D11_TEXTURE2D_DESC {
            Width: width, Height: height, MipLevels: 1, ArraySize: 1, Format: format,
            SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
            Usage: D3D11_USAGE_DEFAULT, BindFlags: 0, CPUAccessFlags: 0, MiscFlags: 0,
        };
        let data = D3D11_SUBRESOURCE_DATA { pSysMem: pixels.as_ptr().cast(),
                                         SysMemPitch: width * 4, SysMemSlicePitch: width * height * 4 };
        let mut texture = None;
        unsafe { device.CreateTexture2D(&description, Some(&data), Some(&mut texture)) }.unwrap();
        texture.unwrap()
    }

    fn staging_test_regions() -> Vec<RegionDef> {
        vec![RegionDef { name: "lobby".into(), x1: 0.0, y1: 0.0, x2: 0.25, y2: 0.25 }]
    }

    fn assert_staging_pixels(image: &RawImage) {
        assert_eq!(image.row_pitch, image.width * 4);
        assert_eq!(image.raw.len(), image.row_pitch * image.height);
        assert_eq!(&image.raw[..4], &[17, 31, 223, 255]);
        assert_eq!(&image.raw[image.raw.len() - 4..], &[17, 31, 223, 255]);
    }

    fn startup_test_job(timestamp: f64) -> OcrJob {
        OcrJob::Frames { scale: 1, full: None, regions: Vec::new(), captured_at: timestamp,
                        requested: false, width: 1, height: 1 }
    }

    fn startup_test_timestamp(job: OcrJob) -> f64 {
        match job { OcrJob::Frames { captured_at, .. } => captured_at,
                    _ => panic!("Expected retained frame job") }
    }

    #[test]
    fn capture_transition_single_callback_publishes_resized_or_new_device_snapshot() {
        let (sender, receiver) = mpsc::sync_channel(1);
        let slot = Mutex::new(None);
        let mut deferred = None;
        let mut previous = (0, 0);
        let definitions = [RegionDef { name: "lobby".into(), x1: 0.0, y1: 0.0, x2: 1.0, y2: 1.0 }];
        assert!(sender.try_send(startup_test_job(1.0)).is_ok());
        let mut snapshots = Vec::new();
        for (size, device_changed, timestamp, color) in [
            ((4, 4), false, 100.0, 10u8),
            ((4, 4), false, 101.0, 20), // Unchanged callbacks do not force synchronous reads.
            ((6, 4), false, 102.0, 30), // Only one callback at the resized geometry.
            ((6, 4), true, 103.0, 40),  // Only one callback from a replacement device.
        ] {
            if needs_seed_snapshot(previous, size, device_changed) {
                let image = RawImage { raw: [color, 31, 223, 255].repeat((size.0 * size.1) as usize),
                                       width: size.0 as usize, height: size.1 as usize,
                                       row_pitch: size.0 as usize * 4 };
                publish_startup_job(&slot, &sender,
                    initial_detection_job(image, 1, &definitions, "lobby", false, timestamp));
                // No second callback or ordinary-queue space is needed.
                let job = receive_ocr_job(&slot, &receiver, &mut deferred).unwrap();
                let OcrJob::Frames { full, regions, captured_at, width, height, requested, .. } = job
                    else { panic!("Capture transition must yield a frame snapshot") };
                assert_eq!((width, height), size);
                assert_eq!(captured_at, timestamp);
                assert!(!requested);
                assert_eq!(&full.unwrap().raw[..4], &[color, 31, 223, 255]);
                assert_eq!(&regions[0].1.raw[..4], &[color, 31, 223, 255]);
                snapshots.push(timestamp);
            }
            previous = size;
        }
        assert_eq!(snapshots, [100.0, 102.0, 103.0]);
        assert!(slot.lock().unwrap().is_none());
        assert_eq!(startup_test_timestamp(receive_ocr_job(&slot, &receiver, &mut deferred).unwrap()), 1.0);
    }

    #[test]
    fn startup_full_channel_retains_first_snapshot_ahead_of_ordinary_work() {
        let (sender, receiver) = mpsc::sync_channel(1);
        let slot = Mutex::new(None);
        let mut deferred = None;
        assert!(sender.try_send(startup_test_job(1.0)).is_ok());
        publish_startup_job(&slot, &sender, startup_test_job(100.0));
        assert_eq!(startup_test_timestamp(receive_ocr_job(&slot, &receiver, &mut deferred).unwrap()), 100.0);
        assert_eq!(startup_test_timestamp(receive_ocr_job(&slot, &receiver, &mut deferred).unwrap()), 1.0);
        assert!(slot.lock().unwrap().is_none());
        assert!(matches!(receiver.try_recv(), Err(mpsc::TryRecvError::Empty)));
    }

    #[test]
    fn startup_repeated_publish_coalesces_to_one_latest_snapshot_with_full_channel() {
        let (sender, receiver) = mpsc::sync_channel(1);
        let slot = Mutex::new(None);
        let mut deferred = None;
        assert!(sender.try_send(startup_test_job(1.0)).is_ok());
        for timestamp in 100..132 { publish_startup_job(&slot, &sender, startup_test_job(f64::from(timestamp))); }
        assert_eq!(startup_test_timestamp(receive_ocr_job(&slot, &receiver, &mut deferred).unwrap()), 131.0);
        assert_eq!(startup_test_timestamp(receive_ocr_job(&slot, &receiver, &mut deferred).unwrap()), 1.0);
        assert!(slot.lock().unwrap().is_none());
        assert!(matches!(receiver.try_recv(), Err(mpsc::TryRecvError::Empty)));
    }

    #[test]
    fn startup_publish_wakes_an_idle_receiver_without_polling() {
        let (sender, receiver) = mpsc::sync_channel(1);
        let slot = Arc::new(Mutex::new(None));
        let barrier = Arc::new(Barrier::new(2));
        let (completed, result) = mpsc::channel();
        let worker_slot = Arc::clone(&slot);
        let worker_barrier = Arc::clone(&barrier);
        let worker = std::thread::spawn(move || {
            worker_barrier.wait();
            let job = receive_ocr_job(&worker_slot, &receiver, &mut None).unwrap();
            completed.send(startup_test_timestamp(job)).unwrap();
        });
        barrier.wait();
        publish_startup_job(&slot, &sender, startup_test_job(100.0));
        assert_eq!(result.recv_timeout(Duration::from_secs(1)).unwrap(), 100.0);
        worker.join().unwrap();
    }

    #[test]
    fn startup_publish_during_receive_defers_ordinary_job_and_drains_wake_once() {
        let (sender, receiver) = mpsc::sync_channel(1);
        let slot = Mutex::new(None);
        let mut deferred = None;
        assert!(sender.try_send(startup_test_job(1.0)).is_ok());
        let ordinary = receiver.recv().unwrap(); // Consumer passed its first empty-slot check.
        publish_startup_job(&slot, &sender, startup_test_job(100.0));
        let first = prioritize_startup_job(&slot, ordinary, &mut deferred);
        assert_eq!(startup_test_timestamp(first), 100.0);
        assert_eq!(startup_test_timestamp(receive_ocr_job(&slot, &receiver, &mut deferred).unwrap()), 1.0);
        assert!(matches!(receive_ocr_job(&slot, &receiver, &mut deferred).unwrap(), OcrJob::WakeStartup));
        assert!(matches!(receiver.try_recv(), Err(mpsc::TryRecvError::Empty)));
    }

    #[test]
    fn readback_idle_stop_wake_releases_blocking_receiver_without_polling() {
        let (sender, receiver) = mpsc::sync_channel(1);
        let slot = Arc::new(Mutex::new(None));
        let (finished, result) = mpsc::channel();
        let worker = std::thread::spawn(move || {
            let job = receive_ocr_job_timed(&slot, &receiver, &mut None, None).unwrap();
            assert!(matches!(job, OcrJob::WakeStartup));
            finished.send(()).unwrap();
        });
        assert!(sender.try_send(OcrJob::WakeStartup).is_ok());
        result.recv_timeout(Duration::from_secs(1)).unwrap();
        worker.join().unwrap();
    }

    #[test]
    fn first_frame_job_keeps_capture_metadata_and_extracts_needed_regions_from_same_pixels() {
        let mut raw = vec![0xEE; 24 * 4];
        for row in 0..4 {
            for column in 0..4 {
                let start = row * 24 + column * 4;
                raw[start..start + 4].copy_from_slice(&[column as u8, row as u8, 200, 255]);
            }
        }
        let image = RawImage { raw, width: 4, height: 4, row_pitch: 24 };
        let definitions = vec![
            RegionDef { name: "lobby".into(), x1: 0.5, y1: 0.5, x2: 1.0, y2: 1.0 },
            RegionDef { name: "hud".into(), x1: 0.0, y1: 0.0, x2: 1.0, y2: 1.0 },
            RegionDef { name: "endgame".into(), x1: 0.0, y1: 0.0, x2: 1.0, y2: 1.0 },
            RegionDef { name: "killfeed".into(), x1: 0.0, y1: 0.0, x2: 1.0, y2: 1.0 },
        ];
        let job = initial_detection_job(image, 2, &definitions, "lobby", false, 123.25);
        let OcrJob::Frames { scale, full, regions, captured_at, requested, width, height } = job
            else { panic!("First frame must create a detection job") };
        assert_eq!((scale, width, height), (2, 4, 4));
        assert_eq!(captured_at, 123.25);
        assert!(!requested);
        let full = full.expect("First job always includes a preview");
        assert_eq!(full.row_pitch, 24);
        assert_eq!(&full.raw[16..24], &[0xEE; 8]);
        assert_eq!(regions.iter().map(|(name, _)| name.as_str()).collect::<Vec<_>>(), ["lobby", "hud"]);
        assert_eq!((regions[0].1.width, regions[0].1.height, regions[0].1.row_pitch), (2, 2, 8));
        assert_eq!(&regions[0].1.raw[..4], &[2, 2, 200, 255]);
        assert_eq!(&regions[0].1.raw[12..], &[3, 3, 200, 255]);
        let jpeg = bgra_to_jpeg(&full, scale, 90).expect("First preview JPEG");
        let decoded = image::load_from_memory(&jpeg).unwrap();
        assert_eq!((decoded.width(), decoded.height()), (2, 2));
    }

    #[test]
    #[ignore = "Bounded single-texture hardware readback, no capture window or future callback"]
    fn first_frame_single_owned_4k_texture_produces_preview_and_regions_immediately() {
        let device = staging_test_device();
        let texture = staging_test_texture(&device, 3840, 2160, DXGI_FORMAT_B8G8R8A8_UNORM);
        let image = read_texture_raw(&texture).expect("One-shot readback without another callback");
        assert_staging_pixels(&image);
        let job = initial_detection_job(image, 2, &staging_test_regions(), "lobby", false, 400.25);
        let OcrJob::Frames { scale, full, regions, captured_at, requested, width, height } = job
            else { panic!("First frame detection job") };
        assert_eq!((width, height, scale), (3840, 2160, 2));
        assert_eq!(captured_at, 400.25);
        assert!(!requested);
        let full = full.unwrap();
        assert_eq!((full.width, full.height), (3840, 2160));
        assert_eq!((regions[0].1.width, regions[0].1.height), (960, 540));
        assert_staging_pixels(&regions[0].1);
        let jpeg = bgra_to_jpeg(&full, scale, 90).expect("Preview JPEG from only captured texture");
        assert!(jpeg.len() > 1000);
        eprintln!("[first-frame-test] Single owned4K texture produced preview={}bytes regions={} at={}",
                  jpeg.len(), regions.len(), captured_at);
    }


    #[test]
    fn odd_window_sizes_are_encoded_without_cropping_the_source() {
        assert_eq!(encoder_dimensions(1919, 1079, None), (1920, 1080));
    }

    #[test]
    fn downscale_keeps_ultrawide_aspect_and_small_sources() {
        assert_eq!(encoder_dimensions(3440, 1440, Some(1080)), (2580, 1080));
        assert_eq!(encoder_dimensions(1280, 720, Some(1440)), (1280, 720));
    }
    #[test]
    fn browser_titles_cannot_claim_game_capture_identity() {
        let profile = CaptureProfile {
            regions: Default::default(),
            process_names: vec!["Marathon.exe".into()],
            window_titles: vec!["Marathon".into()],
        };
        assert!(window_matches_profile(
            "marathon.exe",
            "Marathon - renamed game window",
            &profile
        ));
        assert!(window_matches_profile("Marathon", "Marathon", &profile));
        assert!(!window_matches_profile("chrome.exe", "Marathon", &profile));
        assert!(!window_matches_profile(
            "chrome.exe",
            "Marathon gameplay - YouTube",
            &profile
        ));
        assert!(!window_matches_profile(
            "marathon.exe.exe",
            "Marathon",
            &profile
        ));
        assert!(window_matches_profile("", "Marathon", &profile));
        assert!(!window_matches_profile(
            "",
            "Marathon gameplay - YouTube",
            &profile
        ));
    }
}
