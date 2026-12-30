#![forbid(unsafe_code)]

pub mod request;
pub mod response;

/// Content-Length uses decimal digits only. Rust's integer parser also accepts a leading '+'.
pub fn parse_content_length(value: &[u8]) -> Option<u64> {
    if !value.iter().all(u8::is_ascii_digit) {
        return None;
    }
    std::str::from_utf8(value).ok()?.parse().ok()
}
