//! An owned GPU latest-frame mailbox and cadence-bounded CPU readback.
use std::sync::{atomic::{AtomicBool, AtomicU64, Ordering}, Mutex};
use std::time::{Duration, Instant};
use windows::core::Interface;
use windows::Win32::Graphics::Direct3D11::*;
use windows::Win32::Graphics::Dxgi::{Common::*, DXGI_ERROR_WAS_STILL_DRAWING};
use super::{extract_full, OcrJob, RawImage, RegionDef};

pub(super) fn supported_format(format: DXGI_FORMAT) -> bool {
    format == DXGI_FORMAT_B8G8R8A8_UNORM || format == DXGI_FORMAT_B8G8R8A8_UNORM_SRGB
}

#[derive(Clone, Copy, Debug)]
pub(super) struct FrameInfo {
    pub version: u64,
    pub captured_at: f64,
    pub width: u32,
    pub height: u32,
}

struct GpuFrame {
    texture: ID3D11Texture2D,
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    format: DXGI_FORMAT,
    info: FrameInfo,
}
// These are owned D3D11 resources, never a retained WGC surface. All immediate
// context API calls are MT-protected; the mutex orders GPU copies with metadata.
unsafe impl Send for GpuFrame {}

pub(super) struct LatestFrame {
    frame: Mutex<Option<GpuFrame>>,
    armed: AtomicBool,
    sequence: AtomicU64,
}

impl LatestFrame {
    pub fn new() -> Self {
        Self { frame: Mutex::new(None), armed: AtomicBool::new(false), sequence: AtomicU64::new(0) }
    }

    pub fn publish(&self, source: &ID3D11Texture2D, captured_at: f64, notify: bool) -> Option<bool> {
        let device: ID3D11Device = unsafe { source.GetDevice() }.ok()?;
        let mut description = D3D11_TEXTURE2D_DESC::default();
        unsafe { source.GetDesc(&mut description) };
        if !supported_format(description.Format) {
            *self.frame.lock().unwrap() = None;
            self.armed.store(false, Ordering::Release);
            return None;
        }
        let mut latest = self.frame.lock().unwrap();
        let replace = latest.as_ref().is_none_or(|old| old.device != device ||
            old.info.width != description.Width || old.info.height != description.Height || old.format != description.Format);
        if replace {
            // A failed reallocation must not leave an older device/geometry
            // available to satisfy a request for this superseding frame.
            *latest = None;
            let context = unsafe { device.GetImmediateContext() }.ok()?;
            let protected: ID3D11Multithread = context.cast().ok()?;
            unsafe { let _ = protected.SetMultithreadProtected(true); }
            if !unsafe { protected.GetMultithreadProtected() }.as_bool() { return None; }
            let descriptor = D3D11_TEXTURE2D_DESC { Usage: D3D11_USAGE_DEFAULT, BindFlags: 0,
                CPUAccessFlags: 0, MiscFlags: 0, ..description };
            let mut texture = None;
            unsafe { device.CreateTexture2D(&descriptor, None, Some(&mut texture)) }.ok()?;
            *latest = Some(GpuFrame { texture: texture?, device, context, format: description.Format,
                info: FrameInfo { version: 0, captured_at, width: description.Width, height: description.Height } });
        }
        let latest = latest.as_mut()?;
        unsafe {
            latest.context.CopyResource(&latest.texture, source);
            latest.context.Flush();
        }
        latest.info.captured_at = captured_at;
        latest.info.version = self.sequence.fetch_add(1, Ordering::Relaxed) + 1;
        Some(notify && !self.armed.swap(true, Ordering::AcqRel))
    }

    pub fn info(&self) -> Option<FrameInfo> { self.frame.lock().unwrap().as_ref().map(|frame| frame.info) }

    pub fn acknowledge(&self, captured_at: f64) {
        let latest = self.frame.lock().unwrap();
        if latest.as_ref().is_none_or(|frame| frame.info.captured_at <= captured_at) {
            self.armed.store(false, Ordering::Release);
        }
    }
}

#[derive(Default)]
pub(super) struct Request {
    pub requested: bool,
    pub screenshot: Option<String>,
    pub force: bool,
}
impl Request { pub fn any(&self) -> bool { self.requested || self.screenshot.is_some() || self.force } }

struct Pending {
    info: FrameInfo,
    started: Instant,
    full: bool,
    request: Request,
    regions: Vec<(String, D3D11_BOX)>,
}

// The staging slot can contain data from a previous scan outside these boxes.
// Read only rows that were copied by this submission. The mapping is owned by
// the worker and stays valid until its Unmap below.
unsafe fn mapped_region(data: *const u8, pitch: usize, rect: &D3D11_BOX) -> RawImage {
    let width = (rect.right - rect.left) as usize;
    let height = (rect.bottom - rect.top) as usize;
    let row_pitch = width * 4;
    let mut raw = Vec::with_capacity(row_pitch * height);
    for y in rect.top..rect.bottom {
        let offset = y as usize * pitch + rect.left as usize * 4;
        raw.extend_from_slice(unsafe { std::slice::from_raw_parts(data.add(offset), row_pitch) });
    }
    RawImage { raw, width, height, row_pitch }
}

pub(super) struct Output {
    pub frame: OcrJob,
    pub screenshot: Option<OcrJob>,
}

pub(super) struct ReadbackPump {
    textures: [Option<ID3D11Texture2D>; 2],
    pending: [Option<Pending>; 2],
    device: Option<ID3D11Device>,
    context: Option<ID3D11DeviceContext>,
    geometry: (u32, u32, DXGI_FORMAT),
    next_due: Instant,
    retry_after: Instant,
    last_captured: f64,
    last_full_captured: f64,
    last_full_at: Instant,
    preview_interval: Duration,
    tick: u64,
    pub completed: u64,
    pub busy: u64,
    pub errors: u64,
    last_error_log: Instant,
    last_map_hresult: Option<i32>,
    pub error: Option<String>,
    retry_request: Request,
}

impl ReadbackPump {
    pub fn new(now: Instant) -> Self {
        Self { textures: [None, None], pending: [None, None], device: None, context: None,
            geometry: (0, 0, DXGI_FORMAT_UNKNOWN), next_due: now, retry_after: now,
            last_captured: f64::NEG_INFINITY, last_full_captured: f64::NEG_INFINITY,
            last_full_at: now, preview_interval: Duration::from_secs(2),
            tick: 0, completed: 0, busy: 0, errors: 0,
            last_error_log: now, last_map_hresult: None, error: None, retry_request: Request::default() }
    }

    pub fn observe_seed(&mut self, captured_at: f64, now: Instant, interval: Duration) {
        self.last_captured = self.last_captured.max(captured_at);
        self.last_full_captured = self.last_full_captured.max(captured_at);
        self.last_full_at = now;
        self.next_due = now + interval;
        let canceled: Vec<_> = self.pending.iter_mut().filter_map(|pending|
            if pending.as_ref().is_some_and(|job| job.info.captured_at < captured_at) { pending.take() } else { None }).collect();
        for canceled in canceled { self.requeue(canceled.request); }
    }

    pub fn requeue(&mut self, request: Request) {
        self.retry_request.requested |= request.requested;
        self.retry_request.force |= request.force || request.any();
        if request.screenshot.is_some() { self.retry_request.screenshot = request.screenshot; }
    }
    pub fn has_retry(&self) -> bool { self.retry_request.any() }
    pub fn take_retry(&mut self) -> Request { std::mem::take(&mut self.retry_request) }

    pub fn available(&self) -> bool { self.pending.iter().any(Option::is_none) }

    pub fn preview_cadence(&mut self, interval: Duration, every: u64) {
        self.preview_interval = interval.saturating_mul(every.min(u64::from(u32::MAX)) as u32)
            .min(Duration::from_secs(2));
    }

    pub fn full_due(&self, latest: &LatestFrame, now: Instant) -> bool {
        latest.info().is_some_and(|frame| frame.captured_at > self.last_full_captured &&
            !self.pending.iter().flatten().any(|pending| pending.info.captured_at >= frame.captured_at &&
                (pending.full || pending.request.requested)) && now >= self.last_full_at + self.preview_interval)
    }

    pub fn due(&self, latest: &LatestFrame, now: Instant, requested: bool) -> bool {
        self.available() && now >= self.retry_after && latest.info().is_some_and(|frame|
            requested || (frame.captured_at > self.last_captured && now >= self.next_due) || self.full_due(latest, now))
    }

    fn ensure(&mut self, texture: &ID3D11Texture2D) -> Option<()> {
        let device: ID3D11Device = unsafe { texture.GetDevice() }.ok()?;
        let mut descriptor = D3D11_TEXTURE2D_DESC::default();
        unsafe { texture.GetDesc(&mut descriptor) };
        let geometry = (descriptor.Width, descriptor.Height, descriptor.Format);
        if self.device.as_ref() == Some(&device) && self.geometry == geometry && self.textures.iter().all(Option::is_some) {
            return Some(());
        }
        // Old staging leases are worker-owned and unmapped between polls. GPU
        // command references retain their storage after a resize/device reset.
        let canceled: Vec<_> = self.pending.iter_mut().filter_map(Option::take).collect();
        for old in canceled { self.requeue(old.request); }
        self.context = Some(unsafe { device.GetImmediateContext() }.ok()?);
        self.device = Some(device.clone());
        self.geometry = geometry;
        descriptor.Usage = D3D11_USAGE_STAGING;
        descriptor.BindFlags = 0;
        descriptor.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
        descriptor.MiscFlags = 0;
        for texture in &mut self.textures {
            *texture = None;
            unsafe { device.CreateTexture2D(&descriptor, None, Some(texture)) }.ok()?;
        }
        Some(())
    }

    pub fn submit<'a>(&mut self, latest: &LatestFrame, request: Request, full: bool,
                  now: Instant, interval: Duration, regions: impl Iterator<Item = &'a RegionDef>) -> Result<(), Request> {
        let source = latest.frame.lock().unwrap().as_ref().map(|frame| frame.texture.clone());
        if source.as_ref().and_then(|texture| self.ensure(texture)).is_none() {
            self.retry_after = now + interval.max(Duration::from_millis(250));
            return Err(request);
        }
        let Some(index) = self.pending.iter().position(Option::is_none) else { return Err(request); };
        let locked = latest.frame.lock().unwrap();
        let Some(frame) = locked.as_ref() else { return Err(request); };
        if self.device.as_ref() != Some(&frame.device) ||
            self.geometry != (frame.info.width, frame.info.height, frame.format) {
            self.retry_after = now + Duration::from_millis(25);
            return Err(request);
        }
        let regions: Vec<_> = regions.filter_map(|region|
            region.pixel_box(frame.info.width, frame.info.height).map(|rect| (region.name.clone(), rect))
        ).collect();
        let staging = self.textures[index].as_ref().unwrap();
        unsafe {
            // Same immediate-context ordering makes this staging copy refer to
            // exactly this metadata version before the producer overwrites DEFAULT.
            if full || request.requested || request.screenshot.is_some() {
                frame.context.CopyResource(staging, &frame.texture);
            } else {
                for (_, rect) in &regions {
                    frame.context.CopySubresourceRegion(staging, 0, rect.left, rect.top, 0,
                                                        &frame.texture, 0, Some(rect));
                }
            }
            frame.context.Flush();
        }
        latest.armed.store(false, Ordering::Release);
        self.last_captured = self.last_captured.max(frame.info.captured_at);
        self.pending[index] = Some(Pending { info: frame.info, started: now, full, request, regions });
        self.next_due = now + interval;
        self.tick += 1;
        Ok(())
    }

    pub fn wants_full(&self, fast: bool, every: u64) -> bool { fast || self.tick % every.max(1) == 0 }

    pub fn poll(&mut self, now: Instant) -> Option<Output> {
        let index = (0..2).filter(|index| self.pending[*index].is_some()).min_by(|left, right|
            self.pending[*left].as_ref().unwrap().info.captured_at.total_cmp(&self.pending[*right].as_ref().unwrap().info.captured_at))?;
        let pending = self.pending[index].as_ref()?;
        let context = self.context.as_ref()?;
        let texture = self.textures[index].as_ref()?;
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        if let Err(error) = unsafe { context.Map(texture, 0, D3D11_MAP_READ, D3D11_MAP_FLAG_DO_NOT_WAIT.0 as u32, Some(&mut mapped)) } {
            if self.last_map_hresult != Some(error.code().0) || now.duration_since(self.last_error_log) >= Duration::from_secs(10) {
                eprintln!("[recorder] Worker Map HRESULT=0x{:08X} readbacks={} busy={} errors={}",
                          error.code().0 as u32, self.completed, self.busy, self.errors);
                self.last_map_hresult = Some(error.code().0);
                self.last_error_log = now;
            }
            if error.code() == DXGI_ERROR_WAS_STILL_DRAWING && now.duration_since(pending.started) < Duration::from_secs(2) {
                self.busy += 1;
                return None;
            }
            self.errors += 1;
            self.error = Some(format!("GPU capture readback failed or timed out: {}", error));
            if self.errors == 1 || now.duration_since(self.last_error_log) >= Duration::from_secs(10) {
                eprintln!("[recorder] {}", self.error.as_ref().unwrap());
                self.last_error_log = now;
            }
            if let Some(failed) = self.pending[index].take() { self.requeue(failed.request); }
            self.retry_after = now + Duration::from_millis(500);
            return None;
        }
        let pending = self.pending[index].take().unwrap();
        let full_capture = pending.full || pending.request.requested;
        let info = pending.info;
        let started = pending.started;
        let width = pending.info.width as usize;
        let height = pending.info.height as usize;
        let pitch = mapped.RowPitch as usize;
        let output = if !mapped.pData.is_null() && pitch >= width * 4 {
            pitch.checked_mul(height).map(|length| {
                let regions = pending.regions.into_iter().map(|(name, rect)| {
                    let crop = unsafe { mapped_region(mapped.pData.cast(), pitch, &rect) };
                    (name, crop)
                }).collect();
                let mut full = if pending.full || pending.request.requested || pending.request.screenshot.is_some() {
                    let bytes = unsafe { std::slice::from_raw_parts(mapped.pData.cast::<u8>(), length) };
                    extract_full(bytes, pitch, width, height)
                } else { None };
                let screenshot = pending.request.screenshot.map(|path| OcrJob::SaveScreenshot {
                    path, image: if pending.full || pending.request.requested { full.as_ref().unwrap().clone() }
                                 else { full.take().unwrap() }, captured_at: pending.info.captured_at });
                Output { frame: OcrJob::Frames { scale: if pending.request.requested { 1 } else if width >= 3000 { 2 } else { 1 },
                    full, regions, captured_at: pending.info.captured_at, requested: pending.request.requested,
                    width: pending.info.width, height: pending.info.height }, screenshot }
            })
        } else { None };
        unsafe { context.Unmap(texture, 0) };
        if output.is_some() {
            self.completed += 1;
            if full_capture {
                self.last_full_captured = self.last_full_captured.max(info.captured_at);
                self.last_full_at = started;
            }
        }
        output
    }

    pub fn wait(&self, latest: &LatestFrame, now: Instant, requested: bool) -> Option<Duration> {
        self.wait_with_inspection(latest, now, requested, || {})
    }

    fn wait_with_inspection(&self, latest: &LatestFrame, now: Instant, requested: bool,
                             inspected: impl FnOnce()) -> Option<Duration> {
        // The idle decision and disarming must be one mailbox transaction:
        // a publisher either precedes this inspection or sees armed=false.
        let locked = latest.frame.lock().unwrap();
        let info = locked.as_ref().map(|frame| frame.info);
        inspected();
        let mut wait = self.pending.iter().any(Option::is_some).then_some(Duration::from_millis(25));
        if let Some(frame) = info {
            let mut due = requested.then_some(now);
            if frame.captured_at > self.last_captured { due = Some(due.map_or(self.next_due, |old| old.min(self.next_due))); }
            let needs_preview = frame.captured_at > self.last_full_captured &&
                !self.pending.iter().flatten().any(|pending| pending.info.captured_at >= frame.captured_at &&
                    (pending.full || pending.request.requested));
            if needs_preview {
                let full_at = self.last_full_at + self.preview_interval;
                due = Some(due.map_or(full_at, |old| old.min(full_at)));
            }
            if let Some(due) = due {
            let due = due.max(self.retry_after);
            let delay = due.saturating_duration_since(now).max(Duration::from_millis(1));
            if self.available() { wait = Some(wait.map_or(delay, |old| old.min(delay))); }
            } else { latest.armed.store(false, Ordering::Release); }
        } else { latest.armed.store(false, Ordering::Release); }
        drop(locked);
        wait
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::thread;
    use std::sync::{mpsc, Arc, Barrier, TryLockError};
    use windows::Win32::Foundation::HMODULE;
    use windows::Win32::Graphics::Direct3D::{D3D_DRIVER_TYPE_HARDWARE, D3D_FEATURE_LEVEL_11_0};

    fn device() -> ID3D11Device {
        let mut device = None;
        unsafe { D3D11CreateDevice(None, D3D_DRIVER_TYPE_HARDWARE, HMODULE::default(),
            D3D11_CREATE_DEVICE_BGRA_SUPPORT, Some(&[D3D_FEATURE_LEVEL_11_0]), D3D11_SDK_VERSION,
            Some(&mut device), None, None) }.unwrap();
        device.unwrap()
    }
    fn texture(device: &ID3D11Device, width: u32, color: u8) -> ID3D11Texture2D {
        texture_size(device, width, 4, color)
    }
    fn texture_size(device: &ID3D11Device, width: u32, height: u32, color: u8) -> ID3D11Texture2D {
        let pixels = [color, 19, 201, 255].repeat((width * height) as usize);
        let descriptor = D3D11_TEXTURE2D_DESC { Width: width, Height: height, MipLevels: 1, ArraySize: 1,
            Format: DXGI_FORMAT_B8G8R8A8_UNORM, SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
            Usage: D3D11_USAGE_DEFAULT, BindFlags: 0, CPUAccessFlags: 0, MiscFlags: 0 };
        let data = D3D11_SUBRESOURCE_DATA { pSysMem: pixels.as_ptr().cast(), SysMemPitch: width * 4,
                                         SysMemSlicePitch: width * height * 4 };
        let mut texture = None;
        unsafe { device.CreateTexture2D(&descriptor, Some(&data), Some(&mut texture)) }.unwrap();
        texture.unwrap()
    }
    fn repaint(texture: &ID3D11Texture2D, width: u32, color: u8) {
        let device: ID3D11Device = unsafe { texture.GetDevice() }.unwrap();
        let context = unsafe { device.GetImmediateContext() }.unwrap();
        let mut descriptor = D3D11_TEXTURE2D_DESC::default();
        unsafe { texture.GetDesc(&mut descriptor) };
        let pixels = [color, 19, 201, 255].repeat((width * descriptor.Height) as usize);
        unsafe { context.UpdateSubresource(texture, 0, None, pixels.as_ptr().cast(), width * 4, 0); context.Flush(); }
    }
    fn test_regions() -> [RegionDef; 1] {
        [RegionDef { name: "lobby".into(), x1: 0.0, y1: 0.0, x2: 1.0, y2: 1.0 }]
    }

    #[test]
    #[ignore = "Uses an owned D3D11 texture, optionally seeded with an archived JPEG"]
    fn match_scan_copies_only_its_rectangles_and_screenshot_still_copies_every_pixel() {
        let image = std::env::var_os("RUNLOG_READBACK_TEST_FRAME")
            .map(|path| image::open(path).unwrap().into_rgba8())
            .unwrap_or_else(|| image::RgbaImage::from_fn(287, 151, |x, y| {
                image::Rgba([x as u8, y as u8, (x ^ y) as u8, 255])
            }));
        let (width, height) = image.dimensions();
        let mut pixels = image.into_raw();
        for pixel in pixels.chunks_exact_mut(4) { pixel.swap(0, 2); }
        let profile: super::super::CaptureProfile =
            serde_json::from_str(include_str!("../../app/profiles/marathon.json")).unwrap();
        let regions: Vec<_> = profile.regions.into_iter()
            .filter(|(name, _)| super::super::region_needed(name, "endgame", true))
            .map(|(name, [x1, y1, x2, y2])| RegionDef { name, x1, y1, x2, y2 }).collect();
        let dev = device();
        let context = unsafe { dev.GetImmediateContext() }.unwrap();
        let source = texture_size(&dev, width, height, 91);
        let latest = LatestFrame::new();
        let now = Instant::now();
        let mut pump = ReadbackPump::new(now);
        let tick = Duration::from_millis(500);
        latest.publish(&source, 1.0, false).unwrap();
        assert!(pump.submit(&latest, Request::default(), true, now, tick, regions.iter()).is_ok());
        collect(&mut pump, now);  // Fill the staging slot with a known previous frame.
        unsafe { context.UpdateSubresource(&source, 0, None, pixels.as_ptr().cast(), width * 4, 0); }
        latest.publish(&source, 2.0, false).unwrap();
        assert!(pump.submit(&latest, Request::default(), false, now, tick, regions.iter()).is_ok());
        let OcrJob::Frames { full, regions: actual, captured_at, .. } = collect(&mut pump, now).frame
            else { panic!("Expected a region packet") };
        assert!(full.is_none());
        assert_eq!(captured_at, 2.0);
        assert_eq!(actual.len(), regions.len());
        let mut copied_bytes = 0;
        for ((name, actual), region) in actual.iter().zip(&regions) {
            let expected = super::super::extract_region(&pixels, width as usize * 4,
                                                         width as usize, height as usize, region).unwrap();
            assert_eq!(name, &region.name);
            assert_eq!((actual.width, actual.height), (expected.width, expected.height));
            assert!(actual.raw == expected.raw, "{name} pixels changed");
            copied_bytes += actual.raw.len();
        }
        // (0,0) lies outside every active match region. A whole-frame copy here
        // would replace this sentinel even if the resulting ROI JPEGs looked fine.
        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        let staging = pump.textures[0].as_ref().unwrap();
        let untouched = unsafe {
            context.Map(staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped)).unwrap();
            let pixel = *mapped.pData.cast::<[u8; 4]>();
            context.Unmap(staging, 0);
            pixel
        };
        assert_ne!(&pixels[..4], &[91, 19, 201, 255]);
        assert_eq!(untouched, [91, 19, 201, 255]);
        let request = Request { screenshot: Some("result.jpg".into()), ..Request::default() };
        assert!(pump.submit(&latest, request, false, now, tick, regions.iter()).is_ok());
        let OcrJob::SaveScreenshot { image, .. } = collect(&mut pump, now).screenshot.unwrap()
            else { panic!("Expected full screenshot") };
        assert!(image.raw == pixels, "Screenshot reused pixels from the older staging contents");
        eprintln!("Verified {width}x{height} match scan: {copied_bytes} crop bytes / {} full-frame bytes", pixels.len());
    }

    fn collect(pump: &mut ReadbackPump, submitted: Instant) -> Output {
        let start = Instant::now();
        while start.elapsed() < Duration::from_secs(2) {
            if let Some(output) = pump.poll(submitted + start.elapsed()) { return output; }
            thread::sleep(Duration::from_millis(5));
        }
        panic!("Readback did not finish without further capture callbacks: {:?}", pump.error);
    }
    fn assert_frame(output: Output, captured_at: f64, color: u8, full_expected: bool) {
        let OcrJob::Frames { full, regions, captured_at: actual, .. } = output.frame else { panic!("Frame output"); };
        assert_eq!(actual, captured_at);
        assert_eq!(&regions[0].1.raw[..4], &[color, 19, 201, 255]);
        assert_eq!(full.is_some(), full_expected);
        if let Some(full) = full { assert_eq!(&full.raw[..4], &[color, 19, 201, 255]); }
    }

    #[test]
    fn readback_idle_missing_frame_disarms_an_old_notification_before_blocking() {
        let latest = LatestFrame::new();
        latest.armed.store(true, Ordering::Release); // Failed cache replacement after an earlier wake.
        let now = Instant::now();
        let pump = ReadbackPump::new(now);
        assert!(pump.wait(&latest, now, false).is_none());
        assert!(!latest.armed.swap(true, Ordering::AcqRel), "The next valid publisher must request a wake");
    }

    #[test]
    #[ignore = "Tiny owned GPU mailbox, deterministic idle/publication interleaving"]
    fn readback_idle_inspection_and_disarm_are_atomic_against_an_already_armed_publisher() {
        let source = texture(&device(), 4, 10);
        let latest = Arc::new(LatestFrame::new());
        latest.publish(&source, 100.0, false).unwrap();
        let base = Instant::now();
        let mut pump = ReadbackPump::new(base);
        pump.observe_seed(100.0, base, Duration::from_millis(500));
        // A repeated capture time can arm a wake for pixels already consumed.
        assert_eq!(latest.publish(&source, 100.0, true), Some(true));
        let barrier = Arc::new(Barrier::new(2));
        let (attempted, attempt) = mpsc::channel();
        let (published, publication) = mpsc::channel();
        let producer_latest = Arc::clone(&latest);
        let producer_barrier = Arc::clone(&barrier);
        let producer = thread::spawn(move || {
            producer_barrier.wait();
            let blocked = matches!(producer_latest.frame.try_lock(), Err(TryLockError::WouldBlock));
            attempted.send(blocked).unwrap();
            let mut frame = producer_latest.frame.lock().unwrap();
            let frame = frame.as_mut().unwrap();
            frame.info.captured_at = 101.0;
            frame.info.version += 1;
            published.send(!producer_latest.armed.swap(true, Ordering::AcqRel)).unwrap();
        });
        let wait = pump.wait_with_inspection(&latest, base + Duration::from_secs(5), false, || {
            barrier.wait(); // Producer attempts publication between inspect and idle/disarm.
            assert!(attempt.recv_timeout(Duration::from_secs(1)).unwrap(),
                    "An unlocked info()/acknowledge() implementation admits the lost-wake race here");
        });
        assert!(wait.is_none());
        assert!(publication.recv_timeout(Duration::from_secs(1)).unwrap(),
                "Publication after the atomic idle decision must wake the blocked worker");
        producer.join().unwrap();
        assert!(pump.wait(&latest, base + Duration::from_secs(5), false).is_some());
    }

    #[test]
    fn readback_format_boundary_accepts_bgra8_and_abstains_on_hdr_or_other_channel_layouts() {
        assert!(supported_format(DXGI_FORMAT_B8G8R8A8_UNORM));
        assert!(supported_format(DXGI_FORMAT_B8G8R8A8_UNORM_SRGB));
        for format in [DXGI_FORMAT_R16G16B16A16_FLOAT, DXGI_FORMAT_R10G10B10A2_UNORM,
                       DXGI_FORMAT_R8G8B8A8_UNORM, DXGI_FORMAT_UNKNOWN] {
            assert!(!supported_format(format));
        }
    }

    #[test]
    #[ignore = "Tiny unsupported-format texture, no HDR display/tone mapping or capture"]
    fn readback_unsupported_hdr_texture_never_becomes_bgra_pixels_in_either_readback_path() {
        let device = device();
        let descriptor = D3D11_TEXTURE2D_DESC { Width: 4, Height: 4, MipLevels: 1, ArraySize: 1,
            Format: DXGI_FORMAT_R16G16B16A16_FLOAT, SampleDesc: DXGI_SAMPLE_DESC { Count: 1, Quality: 0 },
            Usage: D3D11_USAGE_DEFAULT, BindFlags: 0, CPUAccessFlags: 0, MiscFlags: 0 };
        let mut unsupported = None;
        unsafe { device.CreateTexture2D(&descriptor, None, Some(&mut unsupported)) }.unwrap();
        let unsupported = unsupported.unwrap();
        let latest = LatestFrame::new();
        let previous = texture(&device, 4, 10);
        latest.publish(&previous, 99.0, false).unwrap();
        assert!(latest.info().is_some());
        assert_eq!(latest.publish(&unsupported, 100.0, true), None);
        assert!(latest.info().is_none());
        assert!(super::super::read_texture_raw(&unsupported).is_none());
    }

    #[test]
    #[ignore = "Bounded owned-texture readback; no desktop/window/encoder capture"]
    fn readback_selected_final_copy_completes_without_another_callback_and_survives_source_reuse() {
        let source = texture_size(&device(), 3840, 2160, 10);
        let latest = LatestFrame::new();
        assert_eq!(latest.publish(&source, 100.0, true), Some(true));
        repaint(&source, 3840, 99); // The WGC-owned producer surface may be reused immediately.
        let now = Instant::now();
        let mut pump = ReadbackPump::new(now);
        assert!(pump.submit(&latest, Request::default(), true, now, Duration::from_millis(500), test_regions().iter()).is_ok());
        assert_frame(collect(&mut pump, now), 100.0, 10, true);
        assert_eq!(pump.completed, 1);
        assert!(pump.wait(&latest, now + Duration::from_secs(10), false).is_none());
        assert!(!pump.due(&latest, now + Duration::from_secs(10), false));
    }

    #[test]
    #[ignore = "Bounded owned-texture cadence contract"]
    fn readback_final_callback_inside_cadence_is_retained_until_deadline_without_future_callbacks() {
        let source = texture(&device(), 4, 10);
        let latest = LatestFrame::new();
        assert_eq!(latest.publish(&source, 100.0, false), Some(false));
        let base = Instant::now();
        let mut pump = ReadbackPump::new(base);
        pump.observe_seed(100.0, base, Duration::from_millis(500));
        repaint(&source, 4, 20);
        assert_eq!(latest.publish(&source, 100.1, true), Some(true));
        assert!(!pump.due(&latest, base + Duration::from_millis(100), false));
        assert_eq!(pump.wait(&latest, base + Duration::from_millis(100), false), Some(Duration::from_millis(400)));
        let due = base + Duration::from_millis(500);
        assert!(pump.due(&latest, due, false));
        assert!(pump.submit(&latest, Request::default(), true, due, Duration::from_millis(500), test_regions().iter()).is_ok());
        assert_frame(collect(&mut pump, due), 100.1, 20, true);
        assert!(pump.wait(&latest, due + Duration::from_secs(5), false).is_none());
    }

    #[test]
    #[ignore = "Bounded owned-texture trailing preview contract"]
    fn readback_unseen_final_full_preview_has_a_two_second_deadline_then_blocks_idle() {
        let source = texture(&device(), 4, 10);
        let latest = LatestFrame::new();
        let base = Instant::now();
        let mut pump = ReadbackPump::new(base);
        pump.preview_cadence(Duration::from_millis(1200), 4);
        pump.observe_seed(100.0, base, Duration::from_millis(1200));
        latest.publish(&source, 100.0, false).unwrap();
        repaint(&source, 4, 20);
        latest.publish(&source, 100.1, true).unwrap();
        let roi_due = base + Duration::from_millis(1200);
        assert!(pump.submit(&latest, Request::default(), false, roi_due, Duration::from_millis(1200), test_regions().iter()).is_ok());
        assert_frame(collect(&mut pump, roi_due), 100.1, 20, false);
        assert_eq!(pump.wait(&latest, roi_due, false), Some(Duration::from_millis(800)));
        let preview_due = base + Duration::from_secs(2);
        assert!(pump.full_due(&latest, preview_due));
        assert!(pump.due(&latest, preview_due, false));
        assert!(pump.submit(&latest, Request::default(), true, preview_due, Duration::from_millis(1200), test_regions().iter()).is_ok());
        assert_frame(collect(&mut pump, preview_due), 100.1, 20, true);
        assert_eq!(pump.completed, 2);
        assert!(pump.wait(&latest, base + Duration::from_secs(30), false).is_none());
        assert!(!pump.due(&latest, base + Duration::from_secs(30), false));
    }

    #[test]
    #[ignore = "Tiny owned textures exercise bounded producer coalescing and staging leases"]
    fn readback_producer_wakes_coalesce_and_two_staging_leases_never_overwrite_each_other() {
        let source = texture(&device(), 4, 0);
        let latest = LatestFrame::new();
        let mut wakes = 0;
        for version in 0..60 {
            repaint(&source, 4, version);
            wakes += usize::from(latest.publish(&source, 100.0 + f64::from(version) / 100.0, true).unwrap());
        }
        assert_eq!(wakes, 1); // No 60Hz worker wake flood while a cadence deadline is armed.
        assert_eq!(latest.info().unwrap().version, 60);
        let now = Instant::now();
        let mut pump = ReadbackPump::new(now);
        assert_eq!(pump.completed, 0);
        assert!(pump.submit(&latest, Request::default(), true, now, Duration::from_millis(500), test_regions().iter()).is_ok());
        repaint(&source, 4, 61);
        assert_eq!(latest.publish(&source, 101.0, true), Some(true));
        assert!(pump.submit(&latest, Request { force: true, ..Request::default() }, true, now, Duration::from_millis(500), test_regions().iter()).is_ok());
        repaint(&source, 4, 62);
        latest.publish(&source, 102.0, true).unwrap();
        assert!(!pump.available());
        assert!(pump.submit(&latest, Request::default(), true, now, Duration::from_millis(500), test_regions().iter()).is_err());
        assert_frame(collect(&mut pump, now), 100.59, 59, true);
        assert_frame(collect(&mut pump, now), 101.0, 61, true);
        assert_eq!(pump.completed, 2);
    }

    #[test]
    #[ignore = "Owned small textures validate static explicit requests and geometry/device reset"]
    fn readback_static_requests_keep_original_capture_time_and_survive_geometry_device_reset() {
        let first = device();
        let second = device();
        let latest = LatestFrame::new();
        let now = Instant::now();
        let mut pump = ReadbackPump::new(now);
        let source = texture(&first, 4, 10);
        latest.publish(&source, 100.0, false).unwrap();
        pump.observe_seed(100.0, now, Duration::from_millis(500));
        assert!(pump.due(&latest, now, true));
        let request = Request { requested: true, screenshot: Some("owned-snapshot.jpg".into()), force: false };
        assert!(pump.submit(&latest, request, true, now, Duration::from_millis(500), test_regions().iter()).is_ok());
        let resized = texture(&first, 6, 20);
        latest.publish(&resized, 101.0, false).unwrap();
        pump.observe_seed(101.0, now, Duration::from_millis(500));
        assert!(pump.has_retry());
        assert!(pump.available());
        let request = pump.take_retry();
        assert!(pump.submit(&latest, request, false, now, Duration::from_millis(500), test_regions().iter()).is_ok());
        let output = collect(&mut pump, now);
        let OcrJob::Frames { captured_at, width, requested, full, .. } = output.frame else { panic!("Frame"); };
        assert_eq!((captured_at, width, requested), (101.0, 6, true));
        assert_eq!(&full.unwrap().raw[..4], &[20, 19, 201, 255]);
        let OcrJob::SaveScreenshot { path, image, captured_at } = output.screenshot.unwrap() else { panic!("Screenshot"); };
        assert_eq!(path, "owned-snapshot.jpg");
        assert_eq!(captured_at, 101.0);
        assert_eq!(&image.raw[..4], &[20, 19, 201, 255]);
        let replacement = texture(&second, 6, 30);
        latest.publish(&replacement, 102.0, false).unwrap();
        let request = Request { requested: true, ..Request::default() };
        assert!(pump.submit(&latest, request, true, now, Duration::from_millis(500), test_regions().iter()).is_ok());
        assert_frame(collect(&mut pump, now), 102.0, 30, true);
        assert_eq!(pump.device.as_ref(), Some(&second));
    }
}
