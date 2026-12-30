use std::borrow::Cow;
use std::collections::BTreeMap;

const MAX_VARS: usize = u16::MAX as usize;
pub const TOO_LARGE: &str = "uwsgi variables exceed 65535 bytes";

/// Encode the standard WSGI packet. The caller streams the HTTP body separately.
/// Header names are the lowercase names provided by Envoy.
pub fn encode(headers: &[(&[u8], &[u8])]) -> Result<Vec<u8>, &'static str> {
    encode_iter(headers.iter().copied())
}

/// Encode borrowed header views without collecting a second copy of the SDK's header list.
pub fn encode_iter<'a>(
    headers: impl Iterator<Item = (&'a [u8], &'a [u8])> + Clone,
) -> Result<Vec<u8>, &'static str> {
    let get = |name: &[u8]| headers.clone().find(|h| h.0 == name).map(|h| h.1);
    let uri = get(b":path").ok_or("missing path")?;
    if !uri.starts_with(b"/") {
        return Err("expected an origin-form path");
    }
    let mut parts = uri.splitn(2, |&c| c == b'?');
    let path = parts.next().unwrap_or_default();
    let query = parts.next().unwrap_or_default();
    let scheme = get(b":scheme").unwrap_or(b"http");
    let authority = get(b":authority")
        .or_else(|| get(b"host"))
        .ok_or("missing host")?;
    let (name, port) = server(authority, scheme)?;

    let mut packet = Packet::new();
    packet.var(b"REQUEST_METHOD", get(b":method").ok_or("missing method")?)?;
    packet.var(b"REQUEST_URI", uri)?;
    packet.var(b"SCRIPT_NAME", b"")?;
    packet.var(b"PATH_INFO", &decode_path(path)?)?;
    packet.var(b"QUERY_STRING", query)?;
    packet.var(b"SERVER_PROTOCOL", b"HTTP/1.1")?;
    packet.var(b"REQUEST_SCHEME", scheme)?;
    if scheme == b"https" {
        packet.var(b"HTTPS", b"on")?;
    }
    packet.var(b"SERVER_NAME", name)?;
    packet.var(b"SERVER_PORT", port)?;
    packet.var(b"HTTP_HOST", authority)?;
    packet.headers(headers, scheme)?;
    Ok(packet.finish())
}

struct Packet {
    bytes: Vec<u8>,
}

impl Packet {
    fn new() -> Self {
        // The fixed WSGI variables alone usually take about 200 bytes.
        let mut bytes = Vec::with_capacity(256);
        bytes.extend_from_slice(&[0; 4]); // Two zero modifiers and a size filled in later.
        Self { bytes }
    }

    fn var(&mut self, key: &[u8], value: &[u8]) -> Result<(), &'static str> {
        self.write_var(key.len(), value, |buf| buf.extend_from_slice(key))
    }

    fn write_var(
        &mut self,
        key_len: usize,
        value: &[u8],
        write_key: impl FnOnce(&mut Vec<u8>),
    ) -> Result<(), &'static str> {
        // The pair's two u16 lengths cancel out the excluded four-byte prefix.
        if self.bytes.len() + key_len + value.len() > MAX_VARS {
            return Err(TOO_LARGE);
        }
        self.bytes
            .extend_from_slice(&(key_len as u16).to_le_bytes());
        let start = self.bytes.len();
        write_key(&mut self.bytes);
        debug_assert_eq!(self.bytes.len() - start, key_len);
        self.bytes
            .extend_from_slice(&(value.len() as u16).to_le_bytes());
        self.bytes.extend_from_slice(value);
        Ok(())
    }

    fn headers<'a>(
        &mut self,
        headers: impl Iterator<Item = (&'a [u8], &'a [u8])> + Clone,
        scheme: &'a [u8],
    ) -> Result<(), &'static str> {
        let connection_fields: Vec<_> = headers
            .clone()
            .filter(|(name, _)| *name == b"connection")
            .flat_map(|(_, value)| value.split(|&c| c == b','))
            .map(<[u8]>::trim_ascii)
            .collect();
        let mut regular = BTreeMap::<&[u8], Cow<'_, [u8]>>::new();
        for (key, value) in headers {
            match key {
                b"content-type" => self.var(b"CONTENT_TYPE", value)?,
                b"content-length" => self.var(b"CONTENT_LENGTH", value)?,
                _ if !forward_header(key, &connection_fields) => continue,
                // uWSGI derives wsgi.url_scheme from this field. Trust Envoy's :scheme.
                b"x-forwarded-proto" => {
                    regular.insert(key, Cow::Borrowed(scheme));
                }
                _ => {
                    let separator = if key == b"cookie" { b"; " } else { b", " };
                    let mut append = |item: &'a [u8]| {
                        regular
                            .entry(key)
                            .and_modify(|previous| {
                                let joined = previous.to_mut();
                                joined.extend_from_slice(separator);
                                joined.extend_from_slice(item);
                            })
                            .or_insert(Cow::Borrowed(item));
                    };
                    // Envoy coalesces XFF lines with bare commas before the SDK
                    // sees them. Use the same separator as other WSGI lists.
                    if key == b"x-forwarded-for" && value.contains(&b',') {
                        for hop in value.split(|&b| b == b',') {
                            append(hop.trim_ascii());
                        }
                    } else {
                        append(value);
                    }
                }
            }
        }

        for (key, value) in regular {
            self.write_var(b"HTTP_".len() + key.len(), &value, |buf| {
                buf.extend_from_slice(b"HTTP_");
                buf.extend(key.iter().map(|&b| match b {
                    b'-' => b'_',
                    _ => b.to_ascii_uppercase(),
                }));
            })?;
        }
        Ok(())
    }

    fn finish(mut self) -> Vec<u8> {
        let size = (self.bytes.len() - 4) as u16;
        self.bytes[1..3].copy_from_slice(&size.to_le_bytes());
        self.bytes
    }
}

fn forward_header(key: &[u8], connection_fields: &[&[u8]]) -> bool {
    if matches!(
        key,
        b"host"
            | b"connection"
            | b"keep-alive"
            | b"upgrade"
            | b"te"
            | b"trailer"
            | b"transfer-encoding"
            | b"proxy"
            | b"proxy-connection"
            | b"proxy-authorization"
            | b"proxy-authenticate"
    ) {
        return false;
    }
    // Skip pseudo-headers and ambiguous names such as x_foo vs x-foo.
    !key.is_empty()
        && key.iter().all(|b| b.is_ascii_alphanumeric() || *b == b'-')
        && !connection_fields
            .iter()
            .any(|field| field.eq_ignore_ascii_case(key))
}

fn server<'a>(authority: &'a [u8], scheme: &[u8]) -> Result<(&'a [u8], &'a [u8]), &'static str> {
    let default = match scheme {
        b"http" => "80",
        b"https" => "443",
        _ => return Err("unsupported scheme"),
    };
    let host = std::str::from_utf8(authority).map_err(|_| "invalid host")?;
    let (name, port) = if let Some(v6) = host.strip_prefix('[') {
        let (ip, suffix) = v6.split_once(']').ok_or("invalid IPv6 host")?;
        (
            ip,
            if suffix.is_empty() {
                default
            } else {
                suffix.strip_prefix(':').ok_or("invalid port")?
            },
        )
    } else {
        host.split_once(':').unwrap_or((host, default))
    };
    if name.is_empty() || port.parse::<u16>().is_err() {
        return Err("invalid host or port");
    }
    Ok((name.as_bytes(), port.as_bytes()))
}

fn decode_path(path: &[u8]) -> Result<Cow<'_, [u8]>, &'static str> {
    if !path.contains(&b'%') {
        if path.contains(&0) {
            return Err("NUL in path");
        }
        return Ok(Cow::Borrowed(path));
    }
    let mut decoded = Vec::with_capacity(path.len());
    let mut bytes = path.iter().copied();
    let hex = |c: u8| (c as char).to_digit(16).map(|d| d as u8);
    while let Some(mut byte) = bytes.next() {
        if byte == b'%' {
            let hi = bytes.next().and_then(hex).ok_or("invalid path escape")?;
            let lo = bytes.next().and_then(hex).ok_or("invalid path escape")?;
            byte = (hi << 4) | lo;
        }
        if byte == 0 {
            return Err("NUL in path");
        }
        decoded.push(byte);
    }
    Ok(Cow::Owned(decoded))
}

#[cfg(test)]
mod tests {
    use super::*;

    const GET: &[(&[u8], &[u8])] = &[
        (b":method", b"GET"),
        (b":path", b"/"),
        (b":authority", b"example.org"),
    ];

    fn unpack(packet: &[u8]) -> BTreeMap<&str, &[u8]> {
        fn field<'a>(rest: &mut &'a [u8]) -> &'a [u8] {
            let n = u16::from_le_bytes([rest[0], rest[1]]) as usize;
            let (value, next) = rest[2..].split_at(n);
            *rest = next;
            value
        }
        assert_eq!([packet[0], packet[3]], [0, 0]);
        assert_eq!(
            u16::from_le_bytes([packet[1], packet[2]]) as usize,
            packet.len() - 4
        );
        let mut rest = &packet[4..];
        let mut result = BTreeMap::new();
        while !rest.is_empty() {
            let key = std::str::from_utf8(field(&mut rest)).unwrap();
            assert!(result.insert(key, field(&mut rest)).is_none());
        }
        result
    }

    #[test]
    fn maps_content_and_combines_headers() {
        let packet = encode(&[
            (b":method", b"POST"),
            (b":path", b"/"),
            (b":scheme", b"https"),
            (b"host", b"[::1]"),
            (b"content-type", b"text/plain"),
            (b"content-length", b"3"),
            (b"x-ok", b""),
            (b"x-ok", b"one"),
            (b"x_ok", b"ignored"),
            (b"x-ok", b"two"),
            (b"cookie", b"a=1"),
            (b"cookie", b"b=2"),
            (b"connection", b"close, X-Local"),
            (b"x-local", b"ignored"),
        ])
        .unwrap();
        let vars = unpack(&packet);
        assert_eq!(vars["SERVER_NAME"], b"::1");
        assert_eq!(vars["SERVER_PORT"], b"443");
        assert_eq!(vars["HTTPS"], b"on");
        assert_eq!(vars["QUERY_STRING"], b"");
        assert_eq!(vars["CONTENT_TYPE"], b"text/plain");
        assert_eq!(vars["CONTENT_LENGTH"], b"3");
        assert_eq!(vars["HTTP_X_OK"], b", one, two");
        assert_eq!(vars["HTTP_COOKIE"], b"a=1; b=2");
        assert!(!vars.contains_key("HTTP_CONNECTION"));
        assert!(!vars.contains_key("HTTP_X_LOCAL"));
        assert!(!vars.contains_key("HTTP_CONTENT_LENGTH"));
    }

    #[test]
    fn formats_combined_and_repeated_forwarded_addresses() {
        let mut fields = GET.to_vec();
        fields.extend_from_slice(&[
            (b"x-forwarded-for", b"192.0.2.1,2001:db8::7, unknown"),
            (b"x-forwarded-for", b"192.0.2.2"),
            (b"x-other", b"a,b"),
        ]);
        let packet = encode(&fields).unwrap();
        let vars = unpack(&packet);
        assert_eq!(
            vars["HTTP_X_FORWARDED_FOR"],
            b"192.0.2.1, 2001:db8::7, unknown, 192.0.2.2"
        );
        assert_eq!(vars["HTTP_X_OTHER"], b"a,b");
    }

    #[test]
    fn uses_envoy_scheme_for_forwarded_proto_and_default_port() {
        for (scheme, forwarded, port) in [("http", "https", "80"), ("https", "http", "443")] {
            let packet = encode(&[
                (b":method", b"GET"),
                (b":path", b"/"),
                (b":authority", b"example.test"),
                (b":scheme", scheme.as_bytes()),
                (b"x-forwarded-proto", forwarded.as_bytes()),
                (b"x-forwarded-proto", b"http"),
            ])
            .unwrap();
            let vars = unpack(&packet);
            assert_eq!(vars["HTTP_X_FORWARDED_PROTO"], scheme.as_bytes());
            assert_eq!(vars["REQUEST_SCHEME"], scheme.as_bytes());
            assert_eq!(vars["SERVER_PORT"], port.as_bytes());
            assert_eq!(vars.contains_key("HTTPS"), scheme == "https");
        }
    }

    #[test]
    fn checks_exact_wire_limit() {
        // A repeated field name counts only once on the wire.
        let name = vec![b'x'; 32768];
        let mut headers = GET.to_vec();
        headers.push((&name, b"a"));
        let available = MAX_VARS - (encode(&headers).unwrap().len() - 4) - b", ".len();
        let data = vec![b'a'; available + 1];
        headers.push((&name, &data[..available]));
        let packet = encode(&headers).unwrap();
        assert_eq!(&packet[..4], &[0, 255, 255, 0]);
        *headers.last_mut().unwrap() = (&name, &data);
        assert_eq!(encode(&headers), Err(TOO_LARGE));
    }

    #[test]
    fn borrows_plain_paths_and_decodes_escapes_once() {
        assert!(matches!(decode_path(b"/a+b"), Ok(Cow::Borrowed(_))));
        assert_eq!(&*decode_path(b"/a%2Fb%2520").unwrap(), b"/a/b%20");
    }

    #[test]
    fn rejects_invalid_paths() {
        for bad in [b"/%".as_slice(), b"/%xx", b"/%00", b"/a\0b", b"/%20\0"] {
            let mut headers = GET.to_vec();
            headers[1].1 = bad;
            assert!(encode(&headers).is_err());
        }
    }
}
