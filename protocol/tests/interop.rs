use uwsgi_protocol::{request, response::Decoder};

#[test]
fn post_matches_standard_wsgi_packet() {
    let packet = request::encode(&[
        (b":method", b"POST"),
        (b":path", b"/?q=1"),
        (b":authority", b"x"),
        (b"content-length", b"3"),
    ])
    .unwrap();

    // The 205 bytes of variables exclude the prefix and the three body bytes.
    assert_eq!(&packet[..4], b"\x00\xcd\x00\x00");
    let mut fields: Vec<&[u8]> = vec![
        b"\x0e\x00REQUEST_METHOD\x04\x00POST",
        b"\x0b\x00REQUEST_URI\x05\x00/?q=1",
        b"\x0b\x00SCRIPT_NAME\x00\x00",
        b"\x09\x00PATH_INFO\x01\x00/",
        b"\x0c\x00QUERY_STRING\x03\x00q=1",
        b"\x0f\x00SERVER_PROTOCOL\x08\x00HTTP/1.1",
        b"\x0e\x00REQUEST_SCHEME\x04\x00http",
        b"\x0b\x00SERVER_NAME\x01\x00x",
        b"\x0b\x00SERVER_PORT\x02\x0080",
        b"\x09\x00HTTP_HOST\x01\x00x",
        b"\x0e\x00CONTENT_LENGTH\x01\x003",
    ];

    // Match whole encoded pairs in any order without decoding their lengths.
    let mut rest = &packet[4..];
    while !rest.is_empty() {
        let index = fields
            .iter()
            .position(|field| rest.starts_with(field))
            .expect("unexpected or malformed WSGI variable");
        rest = &rest[fields.swap_remove(index).len()..];
    }
    assert!(fields.is_empty(), "missing fields: {fields:?}");
}

#[test]
fn truncated_response_after_partial_body_fails() {
    for tail in [b"".as_slice(), b"c"] {
        let mut decoder = Decoder::default();
        let first = decoder
            .feed(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nab", false)
            .unwrap();
        assert_eq!(first.headers.unwrap().0, 200);
        assert_eq!(first.body, b"ab");
        assert!(!first.end);
        assert!(decoder.feed(tail, true).is_err(), "tail={tail:?}");
    }
}

#[test]
fn content_length_ends_the_body_even_with_trailing_bytes() {
    let wire = b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nHeltrailing";
    for split in 0..=wire.len() {
        let mut decoder = Decoder::default();
        let first = decoder.feed(&wire[..split], false).unwrap();
        if first.end {
            assert_eq!(first.body, b"Hel");
        } else {
            let last = decoder.feed(&wire[split..], true).unwrap();
            assert!(last.end);
            assert_eq!([first.body, last.body].concat(), b"Hel");
        }
    }
}
