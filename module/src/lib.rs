//! Envoy's HTTP-to-TCP bridge for the standard WSGI packet type.
#![forbid(unsafe_code)]

use envoy_proxy_dynamic_modules_rust_sdk::{
    declare_upstream_http_tcp_bridge_init_functions, EnvoyUpstreamHttpTcpBridge as Envoy,
    UpstreamHttpTcpBridge, UpstreamHttpTcpBridgeConfig,
};
use uwsgi_protocol::{request, response::Decoder};

declare_upstream_http_tcp_bridge_init_functions!(init, configure);

fn init() -> bool {
    true
}

fn configure(name: &str, config: &[u8]) -> Option<Box<dyn UpstreamHttpTcpBridgeConfig>> {
    if name != "uwsgi" || !config.is_empty() {
        return None;
    }
    Some(Box::new(Config))
}

struct Config;

impl UpstreamHttpTcpBridgeConfig for Config {
    fn new_bridge(&self, _: &dyn Envoy) -> Box<dyn UpstreamHttpTcpBridge> {
        Box::new(Bridge::default())
    }
}

#[derive(Default)]
struct Bridge {
    remaining: u64,
    response: Decoder,
    sent_headers: bool,
    done: bool,
}

impl Bridge {
    fn fail(&mut self, envoy: &dyn Envoy, status: u32, message: &'static str) {
        self.done = true;
        if !self.sent_headers {
            // This is an upstream response. Envoy will forward even an error
            // body verbatim, so a HEAD response must end at its headers.
            if self.response.is_head() {
                envoy.send_response_headers(status, &[], true);
            } else {
                envoy.send_response(status, &[], message.as_bytes());
            }
        }
        // A partial response cannot be replaced. Let Envoy reset the stream
        // on connection close or timeout instead of reporting a clean EOF.
    }
}

impl UpstreamHttpTcpBridge for Bridge {
    fn on_encode_headers(&mut self, envoy: &dyn Envoy, end: bool) {
        let raw = envoy.get_request_headers();
        let headers: Vec<_> = raw
            .iter()
            .map(|(name, value)| (name.as_slice(), value.as_slice()))
            .collect();

        // Determine the method before any validation can issue a local error.
        let head = headers
            .iter()
            .any(|&(k, v)| k == b":method" && v == b"HEAD");
        self.response = Decoder::new(head);

        let mut length = None;
        for &(name, value) in &headers {
            if name != b"content-length" {
                continue;
            }
            let n = std::str::from_utf8(value)
                .ok()
                .and_then(|v| v.parse::<u64>().ok());
            if n.is_none() || length.is_some() || !value.iter().all(u8::is_ascii_digit) {
                return self.fail(envoy, 400, "invalid Content-Length");
            }
            length = n;
        }
        // The WSGI environment must precede the first byte of the body.
        if length.is_none() && !end {
            return self.fail(envoy, 411, "Content-Length required");
        }
        self.remaining = length.unwrap_or(0);
        if end && self.remaining != 0 {
            return self.fail(envoy, 400, "incomplete body");
        }

        match request::encode(&headers) {
            Ok(packet) => envoy.send_upstream_data(&packet, end),
            Err(request::TOO_LARGE) => self.fail(envoy, 431, "WSGI headers too large"),
            Err(reason) => self.fail(envoy, 400, reason),
        }
    }

    fn on_encode_data(&mut self, envoy: &dyn Envoy, end: bool) {
        if self.done {
            return;
        }
        let data = envoy.get_request_buffer();
        let Some(left) = self.remaining.checked_sub(data.len() as u64) else {
            return self.fail(envoy, 400, "excess body");
        };
        if end && left != 0 {
            return self.fail(envoy, 400, "incomplete body");
        }
        self.remaining = left;
        envoy.send_upstream_data(&data, end);
    }

    fn on_encode_trailers(&mut self, envoy: &dyn Envoy) {
        if !self.done {
            // WSGI has no representation for request trailers.
            if self.remaining != 0 {
                return self.fail(envoy, 400, "incomplete body");
            }
            envoy.send_upstream_data(&[], true);
        }
    }

    fn on_upstream_data(&mut self, envoy: &dyn Envoy, eof: bool) {
        if self.done {
            return;
        }
        let data = envoy.get_response_buffer();
        let out = match self.response.feed(&data, eof) {
            Ok(out) => out,
            Err(reason) => return self.fail(envoy, 502, reason),
        };
        self.done = out.end;
        if let Some((status, fields)) = out.headers {
            let headers: Vec<_> = fields
                .iter()
                .map(|(k, v)| (k.as_str(), v.as_slice()))
                .collect();
            let headers_only = out.end && out.body.is_empty();
            self.sent_headers = true;
            envoy.send_response_headers(status, &headers, headers_only);
            if headers_only {
                return;
            }
        }
        if !out.body.is_empty() || out.end {
            envoy.send_response_data(out.body, out.end);
        }
    }
}
