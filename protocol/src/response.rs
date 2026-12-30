//! Incremental decoder for a single uWSGI HTTP response.

use std::collections::HashSet;

const MAX_HEADER_BYTES: usize = 32 * 1024;
const MAX_HEADERS: usize = 100;

type Fields<'a> = Vec<(&'a str, &'a [u8])>;

/// A decoded response chunk with owned, lowercase header fields.
pub type Output<'a> = Decoded<'a, Vec<(String, Vec<u8>)>>;

#[derive(Default, Debug)]
pub struct Decoded<'a, H> {
    pub headers: Option<(u32, H)>,
    pub body: &'a [u8],
    pub end: bool,
}

pub struct Decoder {
    head: bool,
    state: State,
}

enum State {
    Headers(Vec<u8>),
    Body { remaining: Option<u64> },
    Done,
}

impl Default for Decoder {
    fn default() -> Self {
        Self::new(false)
    }
}

impl Decoder {
    pub fn new(head: bool) -> Self {
        Self {
            head,
            state: State::Headers(Vec::new()),
        }
    }

    pub fn is_head(&self) -> bool {
        self.head
    }

    /// Return owned, lowercase headers for callers that keep them across reads.
    pub fn feed<'a>(&mut self, data: &'a [u8], eof: bool) -> Result<Output<'a>, &'static str> {
        let mut storage = Vec::new();
        let out = self.feed_borrowed(data, eof, &mut storage)?;
        Ok(Output {
            headers: out.headers.map(|(status, fields)| {
                let owned = fields
                    .into_iter()
                    .map(|(k, v)| (k.to_ascii_lowercase(), v.to_vec()))
                    .collect();
                (status, owned)
            }),
            body: out.body,
            end: out.end,
        })
    }

    /// Borrow fields in wire order and original case. A split header block moves into
    /// storage on completion, so no borrow of the decoder survives this call.
    /// The body always borrows data. Discard the decoder after an error.
    pub fn feed_borrowed<'a: 'h, 'h>(
        &mut self,
        mut data: &'a [u8],
        eof: bool,
        storage: &'h mut Vec<u8>,
    ) -> Result<Decoded<'a, Fields<'h>>, &'static str> {
        let mut out = Decoded::default();
        if let State::Headers(bytes) = &mut self.state {
            let remaining = MAX_HEADER_BYTES - bytes.len();
            let prefix = &data[..data.len().min(remaining)];
            let Some(n) = header_end(bytes, prefix) else {
                if prefix.len() == remaining {
                    return Err("response headers too large");
                }
                if eof {
                    return Err("incomplete response headers");
                }
                if bytes.is_empty() && !prefix.is_empty() {
                    bytes.reserve(256.max(prefix.len()));
                }
                bytes.extend_from_slice(prefix);
                return Ok(out);
            };
            let (last, rest) = data.split_at(n);
            data = rest;
            let block = if bytes.is_empty() {
                last
            } else {
                bytes.extend_from_slice(last);
                *storage = std::mem::take(bytes);
                storage.as_slice()
            };
            let (status, headers, length) = parse_headers(block)?;
            out.headers = Some((status, headers));
            if self.head || matches!(status, 204 | 304) {
                // A HEAD or 304 Content-Length describes the selected representation.
                self.state = State::Done;
                out.end = true;
                return Ok(out);
            }
            self.state = State::Body { remaining: length };
        }

        let State::Body { remaining } = &mut self.state else {
            return Err("response already complete");
        };

        if let Some(left) = remaining {
            // Only one response can use this upstream connection. Stop at its
            // declared length even when the last read includes trailing bytes.
            let n = (*left).min(data.len() as u64);
            data = &data[..n as usize];
            *left -= n;
            if eof && *left != 0 {
                return Err("truncated response body");
            }
            out.end = *left == 0;
        } else {
            out.end = eof;
        }
        out.body = data;
        if out.end {
            self.state = State::Done;
        }
        Ok(out)
    }
}

// Return the number of new bytes through the first header terminator.
fn header_end(previous: &[u8], current: &[u8]) -> Option<usize> {
    const END: &[u8] = b"\r\n\r\n";
    if !previous.is_empty() {
        // Check the three possible splits before scanning only the new bytes.
        for n in 1..END.len() {
            let (left, right) = END.split_at(END.len() - n);
            if previous.ends_with(left) && current.starts_with(right) {
                return Some(n);
            }
        }
    }
    current
        .windows(END.len())
        .position(|w| w == END)
        .map(|i| i + END.len())
}

fn parse_headers(bytes: &[u8]) -> Result<(u32, Fields<'_>, Option<u64>), &'static str> {
    let mut slots = [std::mem::MaybeUninit::uninit(); MAX_HEADERS];
    let mut response = httparse::Response::new(&mut []);
    let parsed = httparse::ParserConfig::default().parse_response_with_uninit_headers(
        &mut response,
        bytes,
        &mut slots,
    );
    if parsed != Ok(httparse::Status::Complete(bytes.len())) {
        return Err("invalid response headers");
    }
    let status = response
        .code
        .filter(|c| (200..=599).contains(c))
        .ok_or("unsupported status")?;

    let mut length = None;
    let mut headers = Vec::with_capacity(response.headers.len());
    let mut connection_fields = HashSet::new();
    for header in response.headers.iter() {
        let name = header.name;
        if name.eq_ignore_ascii_case("transfer-encoding") {
            return Err("unsupported transfer encoding");
        }
        if name.eq_ignore_ascii_case("connection") || name.eq_ignore_ascii_case("proxy-connection")
        {
            let fields =
                std::str::from_utf8(header.value).map_err(|_| "invalid connection field")?;
            for field in fields.split(',') {
                connection_fields.insert(field.trim().to_ascii_lowercase());
            }
            continue;
        }
        if name.eq_ignore_ascii_case("content-length") {
            let parsed = crate::parse_content_length(header.value);
            if length.is_some() || parsed.is_none() {
                return Err("invalid content length");
            }
            length = parsed;
            if status == 204 {
                continue;
            }
        } else if [
            "keep-alive",
            "proxy-authenticate",
            "proxy-authorization",
            "te",
            "trailer",
            "upgrade",
        ]
        .iter()
        .any(|h| name.eq_ignore_ascii_case(h))
        {
            continue;
        }
        headers.push((name, header.value));
    }
    // Connection can appear after the fields it names.
    if !connection_fields.is_empty() {
        let mut key = String::new();
        headers.retain(|(name, _)| {
            key.clear();
            key.push_str(name);
            key.make_ascii_lowercase();
            !connection_fields.contains(&key)
        });
    }
    Ok((u32::from(status), headers, length))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn all_split_points_preserve_status_duplicates_and_body() {
        let wire = b"HTTP/1.1 201 Created\r\nSet-Cookie: a=b\r\nSet-Cookie: c=d\r\n\
                     X-Internal: hidden\r\nConnection: close, X-INTERNAL\r\nKeep-Alive: 1\r\n\
                     Content-Length: 4\r\n\r\nb\0dy";
        for split in 0..wire.len() {
            let mut decoder = Decoder::default();
            let first = decoder.feed(&wire[..split], false).unwrap();
            assert!(!first.end);
            let last = decoder.feed(&wire[split..], false).unwrap();
            assert!(last.end);
            assert_eq!([first.body, last.body].concat(), b"b\0dy");
            assert_eq!(
                first.headers.xor(last.headers),
                Some((
                    201,
                    vec![
                        ("set-cookie".into(), b"a=b".to_vec()),
                        ("set-cookie".into(), b"c=d".to_vec()),
                        ("content-length".into(), b"4".to_vec()),
                    ]
                ))
            );
        }
    }

    #[test]
    fn close_delimited_body_is_streamed_without_buffering() {
        let mut decoder = Decoder::default();
        for &byte in b"HTTP/1.0 200 OK\r\nX-Key: value\r\n\r" {
            assert!(decoder.feed(&[byte], false).unwrap().headers.is_none());
        }
        let mut data = vec![42; MAX_HEADER_BYTES * 2];
        data[0] = b'\n';
        let out = decoder.feed(&data, false).unwrap();
        assert!(out.headers.is_some());
        assert_eq!(out.body.as_ptr(), data[1..].as_ptr());
        assert!(!out.end);
        assert!(decoder.feed(b"", true).unwrap().end);
    }

    #[test]
    fn borrowed_headers_use_the_input_or_the_completed_block() {
        let wire = b"HTTP/1.1 200 OK\r\nX-Mixed: \xffok\r\ncOnTeNt-LeNgTh: 3\r\n\r\nabc";
        let mut storage = Vec::new();
        for split in [0, 1, wire.len() - 4] {
            let mut decoder = Decoder::default();
            let first = decoder
                .feed_borrowed(&wire[..split], false, &mut storage)
                .unwrap();
            assert!(first.headers.is_none());
            let out = decoder
                .feed_borrowed(&wire[split..], false, &mut storage)
                .unwrap();
            assert!(out.end);
            assert_eq!(out.body.as_ptr(), wire[wire.len() - 3..].as_ptr());
            let (_, fields) = out.headers.unwrap();
            assert_eq!(fields[0], ("X-Mixed", b"\xffok".as_slice()));
            let name = fields[0].0.as_ptr();
            let value = fields[0].1.as_ptr();
            let block = if split == 0 {
                assert_eq!(storage.capacity(), 0);
                &wire[..wire.len() - 3]
            } else {
                assert_eq!(storage, &wire[..wire.len() - 3]);
                storage.as_slice()
            };
            assert!(block.as_ptr_range().contains(&name));
            assert!(block.as_ptr_range().contains(&value));
        }
    }

    #[test]
    fn header_limit_includes_the_terminator_but_not_the_body() {
        for size in [MAX_HEADER_BYTES - 1, MAX_HEADER_BYTES, MAX_HEADER_BYTES + 1] {
            let mut wire = b"HTTP/1.1 200 OK\r\nX: ".to_vec();
            wire.resize(size - 4, b'x');
            wire.extend_from_slice(b"\r\n\r\n");
            wire.resize(size + 65536, b'b');
            for split in [0, size - 4, size - 3, size - 2, size - 1] {
                let mut decoder = Decoder::default();
                let result = decoder
                    .feed(&wire[..split], false)
                    .and_then(|_| decoder.feed(&wire[split..], true));
                if size > MAX_HEADER_BYTES {
                    assert_eq!(result.unwrap_err(), "response headers too large");
                } else {
                    let out = result.unwrap();
                    assert!(out.end);
                    assert_eq!(out.body.as_ptr(), wire[size..].as_ptr());
                    assert_eq!(out.body.len(), 65536);
                }
            }
        }
    }

    #[test]
    fn filters_late_connection_fields_without_collapsing_duplicates() {
        let wire = b"HTTP/1.1 200 OK\r\nX-Foo: private\r\nSet-Cookie: one\r\n\
                     pRoXy-CoNnEcTiOn: X-Bar\r\nX-Bar: private\r\nSET-COOKIE: two\r\n\
                     CoNnEcTiOn: close, x-FOO\r\nuPgRaDe: h2c\r\n\r\n";
        let mut decoder = Decoder::default();
        let mut storage = Vec::new();
        let out = decoder.feed_borrowed(wire, true, &mut storage).unwrap();
        assert_eq!(
            out.headers.unwrap().1,
            [("Set-Cookie", b"one".as_slice()), ("SET-COOKIE", b"two")]
        );
    }

    #[test]
    fn header_only_responses_end_immediately() {
        for (status, head, length) in [
            (200, true, 10),
            (204, false, 0),
            (304, false, 10),
            (200, false, 0),
        ] {
            let mut decoder = Decoder::new(head);
            let wire = format!("HTTP/1.1 {status} OK\r\nContent-Length: {length}\r\n\r\n");
            let out = decoder.feed(wire.as_bytes(), false).unwrap();
            assert!(out.end);
            assert!(out.body.is_empty());
            let (code, headers) = out.headers.unwrap();
            assert_eq!(code, status);
            assert_eq!(headers.is_empty(), status == 204);
            assert!(decoder.feed(b"second response", false).is_err());
        }
    }

    #[test]
    fn malformed_or_unsupported_framing_fails() {
        for wire in [
            "garbage\r\n\r\n",
            "\r\n\r\nHTTP/1.1 200 OK\r\n\r\n",
            "HTTP/1.1 200 OK\n\n",
            "HTTP/1.1 100 Continue\r\n\r\n",
            "HTTP/1.1 200 OK\r\n",
            "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
            "HTTP/1.1 200 OK\r\nContent-Length: +1\r\n\r\nx",
            "HTTP/1.1 200 OK\r\nContent-Length: 18446744073709551616\r\n\r\n",
            "HTTP/1.1 200 OK\r\nContent-Length: 1\r\nContent-Length: 1\r\n\r\nx",
            "HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nx",
        ] {
            assert!(
                Decoder::default().feed(wire.as_bytes(), true).is_err(),
                "{wire:?}"
            );
        }
        assert!(Decoder::default()
            .feed(&[b'x'; MAX_HEADER_BYTES], false)
            .is_err());
    }

    #[test]
    fn header_slots_accept_up_to_the_limit() {
        for n in [0, 1, MAX_HEADERS] {
            let wire = format!("HTTP/1.1 200 OK\r\n{}\r\n", "X: y\r\n".repeat(n));
            let (_, headers, _) = parse_headers(wire.as_bytes()).unwrap();
            assert_eq!(headers.len(), n);
            assert!(headers.iter().all(|(k, v)| *k == "X" && *v == b"y"));
        }
        let many = format!(
            "HTTP/1.1 200 OK\r\n{}\r\n",
            "X: y\r\n".repeat(MAX_HEADERS + 1)
        );
        assert!(Decoder::default().feed(many.as_bytes(), false).is_err());
    }
}
