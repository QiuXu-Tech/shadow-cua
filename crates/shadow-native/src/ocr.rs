// Pure zero-interference Windows 11 WinRT OCR engine.
// Operates strictly on BGRA frames captured via WGC / PrintWindow; zero host input or focus calls.

use crate::capture::CaptureManager;
use crate::protocol::{AppError, AppResult, OcrLine, OcrWindowParams, OcrWindowResult, OcrWord};
use crate::window_mgr::{get_window_rect, hwnd_from_i64};
use std::borrow::Cow;
use std::time::Instant;
use windows::core::HSTRING;
use windows::Globalization::Language;
use windows::Graphics::Imaging::{BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap};
use windows::Media::Ocr::OcrEngine;
use windows::Storage::Streams::DataWriter;

pub fn crop_bgra<'a>(
    bgra: &'a [u8],
    frame_w: u32,
    frame_h: u32,
    region: Option<[i32; 4]>,
) -> AppResult<(u32, u32, i32, i32, Cow<'a, [u8]>)> {
    if frame_w == 0 || frame_h == 0 {
        return Err(AppError::new("OCR_EMPTY_FRAME", "source frame has zero dimension"));
    }
    let expected = (frame_w as usize)
        .checked_mul(frame_h as usize)
        .and_then(|n| n.checked_mul(4))
        .ok_or_else(|| AppError::new("OCR_BAD_FRAME", "frame dimensions overflow"))?;
    if bgra.len() < expected {
        return Err(AppError::new(
            "OCR_BAD_FRAME",
            format!("BGRA buffer too small: got {}, need {}", bgra.len(), expected),
        ));
    }

    let Some([rx, ry, rw, rh]) = region else {
        return Ok((frame_w, frame_h, 0, 0, Cow::Borrowed(&bgra[..expected])));
    };

    if rw <= 0 || rh <= 0 {
        return Err(AppError::new(
            "INVALID_REGION",
            "region width and height must be positive",
        ));
    }

    let fw = frame_w as i32;
    let fh = frame_h as i32;
    let x0 = rx.clamp(0, fw);
    let y0 = ry.clamp(0, fh);
    let x1 = rx.saturating_add(rw).clamp(0, fw);
    let y1 = ry.saturating_add(rh).clamp(0, fh);
    if x1 <= x0 || y1 <= y0 {
        return Err(AppError::new(
            "INVALID_REGION",
            format!("region [{rx}, {ry}, {rw}, {rh}] is outside frame bounds {frame_w}x{frame_h}"),
        ));
    }

    let cw = (x1 - x0) as u32;
    let ch = (y1 - y0) as u32;
    let src_stride = (frame_w as usize) * 4;
    let dst_stride = (cw as usize) * 4;
    let mut out = vec![0u8; dst_stride * (ch as usize)];
    let x_byte = (x0 as usize) * 4;
    for row in 0..(ch as usize) {
        let src_start = ((y0 as usize) + row) * src_stride + x_byte;
        let dst_start = row * dst_stride;
        out[dst_start..dst_start + dst_stride]
            .copy_from_slice(&bgra[src_start..src_start + dst_stride]);
    }
    Ok((cw, ch, x0, y0, Cow::Owned(out)))
}

#[inline]
pub fn offset_ocr_rect(
    local_x: f32,
    local_y: f32,
    local_w: f32,
    local_h: f32,
    crop_offset: (i32, i32),
    win_origin: (i32, i32),
) -> ([i32; 4], [i32; 4]) {
    let rx = local_x.round() as i32 + crop_offset.0;
    let ry = local_y.round() as i32 + crop_offset.1;
    let rw = local_w.round().max(0.0) as i32;
    let rh = local_h.round().max(0.0) as i32;
    let window_rel_rect = [rx, ry, rw, rh];
    let rect = [
        win_origin.0 + rx,
        win_origin.1 + ry,
        win_origin.0 + rx + rw,
        win_origin.1 + ry + rh,
    ];
    (rect, window_rel_rect)
}

fn create_engine_for_tag(tag: &str) -> Option<OcrEngine> {
    let lang = Language::CreateLanguage(&HSTRING::from(tag)).ok()?;
    OcrEngine::TryCreateFromLanguage(&lang).ok()
}

fn create_ocr_engine(requested: &str) -> AppResult<OcrEngine> {
    let trimmed = requested.trim();
    if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("auto") {
        if let Ok(engine) = OcrEngine::TryCreateFromUserProfileLanguages() {
            return Ok(engine);
        }
        for fallback in ["zh-Hans-CN", "en-US"] {
            if let Some(engine) = create_engine_for_tag(fallback) {
                return Ok(engine);
            }
        }
    } else {
        if let Some(engine) = create_engine_for_tag(trimmed) {
            return Ok(engine);
        }
        if let Ok(engine) = OcrEngine::TryCreateFromUserProfileLanguages() {
            return Ok(engine);
        }
        for fallback in ["zh-Hans-CN", "en-US"] {
            if let Some(engine) = create_engine_for_tag(fallback) {
                return Ok(engine);
            }
        }
    }
    Err(AppError::new(
        "OCR_ENGINE_UNAVAILABLE",
        format!("no WinRT OCR engine available for lang='{trimmed}'"),
    ))
}

pub fn ocr_window(
    capture: &mut CaptureManager,
    params: OcrWindowParams,
) -> AppResult<OcrWindowResult> {
    let t0 = Instant::now();
    let hwnd = hwnd_from_i64(params.hwnd)?;
    let win_rect = get_window_rect(hwnd);
    let win_origin = (win_rect[0], win_rect[1]);

    let (frame_w, frame_h, raw_bgra, capture_backend) =
        capture.get_or_capture_raw(params.hwnd, params.prefer_wgc)?;
    let (crop_w, crop_h, offset_x, offset_y, cropped) =
        crop_bgra(&raw_bgra, frame_w, frame_h, params.region)?;

    let engine = create_ocr_engine(&params.lang)?;
    let max_dim = OcrEngine::MaxImageDimension().unwrap_or(10_000);
    if crop_w > max_dim || crop_h > max_dim {
        return Err(AppError::new(
            "OCR_IMAGE_TOO_LARGE",
            format!("image {crop_w}x{crop_h} exceeds OcrEngine max dimension {max_dim}"),
        ));
    }

    let writer = DataWriter::new()
        .map_err(|e| AppError::new("OCR_BUFFER_FAILED", format!("DataWriter::new failed: {e}")))?;
    writer
        .WriteBytes(&cropped)
        .map_err(|e| AppError::new("OCR_BUFFER_FAILED", format!("WriteBytes failed: {e}")))?;
    let buffer = writer
        .DetachBuffer()
        .map_err(|e| AppError::new("OCR_BUFFER_FAILED", format!("DetachBuffer failed: {e}")))?;

    let bitmap = SoftwareBitmap::CreateCopyWithAlphaFromBuffer(
        &buffer,
        BitmapPixelFormat::Bgra8,
        crop_w as i32,
        crop_h as i32,
        BitmapAlphaMode::Ignore,
    )
    .map_err(|e| {
        AppError::new(
            "OCR_BITMAP_FAILED",
            format!("CreateCopyWithAlphaFromBuffer failed: {e}"),
        )
    })?;

    let ocr_res = engine
        .RecognizeAsync(&bitmap)
        .map_err(|e| AppError::new("OCR_FAILED", format!("RecognizeAsync failed: {e}")))?
        .join()
        .map_err(|e| AppError::new("OCR_FAILED", format!("RecognizeAsync join failed: {e}")))?;

    let language = engine
        .RecognizerLanguage()
        .and_then(|l| l.LanguageTag())
        .map(|s| s.to_string())
        .unwrap_or_else(|_| params.lang.clone());
    let full_text = ocr_res.Text().map(|s| s.to_string()).unwrap_or_default();

    let winrt_lines = ocr_res
        .Lines()
        .map_err(|e| AppError::new("OCR_FAILED", format!("Lines() failed: {e}")))?;
    let line_count = winrt_lines.Size().unwrap_or(0);
    let mut lines = Vec::with_capacity(line_count as usize);
    let mut word_count = 0usize;

    for i in 0..line_count {
        let Ok(line) = winrt_lines.GetAt(i) else {
            continue;
        };
        let line_text = line.Text().map(|s| s.to_string()).unwrap_or_default();
        let mut words = Vec::new();
        let mut min_l = i32::MAX;
        let mut min_t = i32::MAX;
        let mut max_r = i32::MIN;
        let mut max_b = i32::MIN;

        if let Ok(winrt_words) = line.Words() {
            let wc = winrt_words.Size().unwrap_or(0);
            words.reserve(wc as usize);
            for j in 0..wc {
                let Ok(w) = winrt_words.GetAt(j) else {
                    continue;
                };
                let w_text = w.Text().map(|s| s.to_string()).unwrap_or_default();
                let br = w.BoundingRect().unwrap_or_default();
                let (rect, window_rel_rect) = offset_ocr_rect(
                    br.X,
                    br.Y,
                    br.Width,
                    br.Height,
                    (offset_x, offset_y),
                    win_origin,
                );
                min_l = min_l.min(window_rel_rect[0]);
                min_t = min_t.min(window_rel_rect[1]);
                max_r = max_r.max(window_rel_rect[0] + window_rel_rect[2]);
                max_b = max_b.max(window_rel_rect[1] + window_rel_rect[3]);
                words.push(OcrWord {
                    text: w_text,
                    rect,
                    window_rel_rect,
                });
                word_count += 1;
            }
        }

        let (line_rect, line_rel) = if min_l <= max_r && min_t <= max_b {
            let rel = [min_l, min_t, max_r - min_l, max_b - min_t];
            let abs = [
                win_origin.0 + rel[0],
                win_origin.1 + rel[1],
                win_origin.0 + rel[0] + rel[2],
                win_origin.1 + rel[1] + rel[3],
            ];
            (abs, rel)
        } else {
            ([0, 0, 0, 0], [0, 0, 0, 0])
        };

        lines.push(OcrLine {
            text: line_text,
            rect: line_rect,
            window_rel_rect: line_rel,
            words,
        });
    }

    let ocr_ms = t0.elapsed().as_secs_f64() * 1000.0;
    Ok(OcrWindowResult {
        hwnd: params.hwnd,
        language,
        text: full_text,
        lines,
        word_count,
        capture_backend: capture_backend.to_string(),
        ocr_ms,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_pattern_bgra(w: u32, h: u32) -> Vec<u8> {
        let mut buf = vec![0u8; (w * h * 4) as usize];
        for y in 0..h {
            for x in 0..w {
                let off = ((y * w + x) * 4) as usize;
                buf[off] = x as u8;
                buf[off + 1] = y as u8;
                buf[off + 2] = (x ^ y) as u8;
                buf[off + 3] = 255;
            }
        }
        buf
    }

    #[test]
    fn test_crop_bgra_none_and_clamped() {
        let src = make_pattern_bgra(10, 8);
        let (w, h, ox, oy, full) = crop_bgra(&src, 10, 8, None).unwrap();
        assert_eq!((w, h, ox, oy), (10, 8, 0, 0));
        assert!(matches!(full, Cow::Borrowed(_)));
        assert_eq!(full.len(), 10 * 8 * 4);

        let (cw, ch, cox, coy, cropped) = crop_bgra(&src, 10, 8, Some([3, 2, 20, 4])).unwrap();
        assert_eq!((cw, ch, cox, coy), (7, 4, 3, 2));
        assert_eq!(cropped.len(), 7 * 4 * 4);
        assert_eq!(&cropped[0..4], &[3, 2, 3 ^ 2, 255]);
        assert_eq!(&cropped[(3 * 7 + 6) * 4..(3 * 7 + 6) * 4 + 4], &[9, 5, 9 ^ 5, 255]);

        let (nw, nh, nox, noy, ncrop) = crop_bgra(&src, 10, 8, Some([-2, -1, 5, 4])).unwrap();
        assert_eq!((nw, nh, nox, noy), (3, 3, 0, 0));
        assert_eq!(&ncrop[0..4], &[0, 0, 0, 255]);

        assert!(crop_bgra(&src, 10, 8, Some([10, 0, 5, 5])).is_err());
        assert!(crop_bgra(&src, 10, 8, Some([0, 0, 0, 5])).is_err());
        assert!(crop_bgra(&src, 10, 8, Some([0, 0, 5, -1])).is_err());
    }

    #[test]
    fn test_offset_ocr_rect() {
        let (abs, rel) = offset_ocr_rect(12.4, 8.6, 40.2, 16.4, (100, 50), (70, 80));
        assert_eq!(rel, [112, 59, 40, 16]);
        assert_eq!(abs, [182, 139, 222, 155]);
    }
}
