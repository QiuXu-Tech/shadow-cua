use windows::Win32::Foundation::HWND;
use windows::Win32::UI::HiDpi::{
    GetDpiForWindow, SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
};

pub fn init_dpi_awareness() -> bool {
    unsafe { SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2).is_ok() }
}

pub fn window_dpi(hwnd: HWND) -> u32 {
    let dpi = unsafe { GetDpiForWindow(hwnd) };
    if dpi == 0 {
        96
    } else {
        dpi
    }
}

pub fn dpi_to_scale(dpi: u32) -> f64 {
    (dpi as f64) / 96.0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_dpi_scale() {
        assert!((dpi_to_scale(96) - 1.0).abs() < 1e-6);
        assert!((dpi_to_scale(144) - 1.5).abs() < 1e-6);
        assert!((dpi_to_scale(192) - 2.0).abs() < 1e-6);
    }
}
