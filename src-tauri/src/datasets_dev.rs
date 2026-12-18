//! Typed dataset requests for debug and release; never a caller-controlled HTTP proxy.
use crate::handshake::Handshake;
use reqwest::{Method, Url, blocking::Client};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{io::Read, time::Duration};

pub const MAX_RESPONSE_BYTES: u64 = 8 * 1024 * 1024;

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ForwardError {
    pub error: String,
    pub detail: String,
    pub context: Value,
}

impl ForwardError {
    pub fn new(code: &str, detail: &str) -> Self {
        Self {
            error: code.into(),
            detail: detail.into(),
            context: json!({}),
        }
    }
}
impl std::fmt::Display for ForwardError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.error, self.detail)
    }
}
impl std::error::Error for ForwardError {}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Region {
    pub l0: u32,
    pub l1: u32,
    pub s0: u32,
    pub s1: u32,
    pub raw: Option<bool>,
}

impl Region {
    fn body(&self) -> Value {
        json!({"l0":self.l0,"l1":self.l1,"s0":self.s0,"s1":self.s1,"raw":self.raw})
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Measurement {
    imaging: String,
    quantity: String,
    calibration: String,
    processing: String,
    instrument: String,
    conditions: String,
    acquisition_batch: String,
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum DatasetRequest {
    BandQuality {
        project_id: String,
        cube_ids: Vec<String>,
        preview: Option<String>,
        diagnose: Option<String>,
        indices: Option<Vec<u32>>,
    },
    Measurements {
        project_id: String,
        cube_ids: Vec<String>,
        preview: Option<String>,
        declaration: Option<Measurement>,
    },
    Import {
        path: String,
        #[serde(default)]
        raw: bool,
        data_path: Option<String>,
        project_id: Option<String>,
        #[serde(default)]
        confirm_new: bool,
    },
    ImportReceipt {
        path: String,
        raw: bool,
        project_id: String,
    },
    Relink {
        project_id: String,
        cube_ids: Vec<String>,
        path: String,
        directory: bool,
        preview_token: Option<String>,
        #[serde(default)]
        accept_partial: bool,
    },
    Get {
        id: String,
    },
    Open {
        id: String,
    },
    Catalog {
        limit: u32,
        offset: u32,
    },
    DeletePreview {
        id: String,
    },
    Delete {
        id: String,
        confirm: bool,
        preview_token: String,
    },
    BatchPreview {
        ids: Vec<String>,
    },
    BatchDelete {
        ids: Vec<String>,
        confirm: bool,
        preview_token: String,
    },
    Preview {
        id: String,
        #[serde(default)]
        band: Option<u32>,
        #[serde(default)]
        bands: Option<String>,
        #[serde(default)]
        stretch: Option<String>,
        #[serde(default)]
        size: Option<String>,
    },
    Band {
        id: String,
        band: u32,
        region: Region,
    },
    Region {
        id: String,
        region: Region,
    },
    SpectraMean {
        id: String,
        region: Region,
    },

}

fn dataset_id(id: &str) -> Result<&str, ForwardError> {
    if id.len() != 36
        || !id.bytes().enumerate().all(|(i, c)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                c == b'-'
            } else {
                c.is_ascii_digit() || (b'a'..=b'f').contains(&c)
            }
        })
    {
        return Err(ForwardError::new(
            "INVALID_DATASET_ID",
            "数据集ID必须为规范UUID",
        ));
    }
    Ok(id)
}

impl DatasetRequest {
    fn destination(&self, port: u16) -> Result<(Url, Method, Option<Value>), ForwardError> {
        let (path, method, body, band) = match self {
            Self::Import {
                path,
                raw,
                data_path,
                confirm_new,
                project_id,
            } => {
                let mut payload = json!({"path":path,"raw":raw,"data_path":data_path,"confirm_new":confirm_new});
                if let Some(id) = project_id {
                    payload["project_id"] = json!(dataset_id(id)?);
                }
                ("/api/v1/datasets/import".to_owned(), Method::POST, Some(payload), None)
            }
            Self::ImportReceipt { path, raw, project_id } => (
                "/api/v1/datasets/import/receipt".to_owned(),
                Method::POST,
                Some(json!({"path":path,"raw":raw,"project_id":dataset_id(project_id)?})),
                None,
            ),
            Self::BandQuality { project_id, cube_ids, preview, diagnose, indices } => {
                if !(1..=200).contains(&cube_ids.len()) {
                    return Err(ForwardError::new("INVALID_REQUEST", "波段配置每次可选 1 至 200 张图片"));
                }
                for id in cube_ids {
                    dataset_id(id)?;
                }
                if let Some(id) = diagnose {
                    dataset_id(id)?;
                }
                let payload = json!({"project_id":dataset_id(project_id)?, "cube_ids":cube_ids,
                    "preview":preview, "diagnose":diagnose, "indices":indices});
                ("/api/v1/datasets/band-quality".to_owned(), Method::POST, Some(payload), None)
            }
            Self::Measurements { project_id, cube_ids, preview, declaration } => {
                if !(1..=200).contains(&cube_ids.len()) || preview.is_some() != declaration.is_some() {
                    return Err(ForwardError::new("INVALID_REQUEST", "请核对测量信息，每次可选 1 至 200 张图片"));
                }
                for id in cube_ids {
                    dataset_id(id)?;
                }
                let payload = json!({"project_id": dataset_id(project_id)?, "cube_ids": cube_ids,
                    "preview": preview, "declaration": declaration});
                ("/api/v1/datasets/measurements".to_owned(), Method::POST, Some(payload), None)
            }
            Self::Relink { project_id, cube_ids, path, directory, preview_token, accept_partial } => {
                if !(1..=200).contains(&cube_ids.len()) {
                    return Err(ForwardError::new("INVALID_RELINK", "每次可重连 1 至 200 个样品"));
                }
                for id in cube_ids {
                    dataset_id(id)?;
                }
                let payload = json!({"project_id":dataset_id(project_id)?, "cube_ids":cube_ids,
                    "path":path, "directory":directory, "preview_token":preview_token, "accept_partial":accept_partial});
                ("/api/v1/datasets/relink".to_owned(), Method::POST, Some(payload), None)
            }
            Self::Get { id } => (
                format!("/api/v1/datasets/{}", dataset_id(id)?),
                Method::GET,
                None,
                None,
            ),
            Self::Open { id } => (
                format!("/api/v1/datasets/{}/open", dataset_id(id)?),
                Method::GET,
                None,
                None,
            ),
            Self::Catalog { .. } => (
                "/api/v1/datasets/catalog".to_owned(),
                Method::GET,
                None,
                None,
            ),
            Self::DeletePreview { id } => (
                format!("/api/v1/datasets/{}/delete/preview", dataset_id(id)?),
                Method::GET,
                None,
                None,
            ),
            Self::Delete {
                id,
                confirm,
                preview_token,
            } => (
                format!("/api/v1/datasets/{}/delete", dataset_id(id)?),
                Method::POST,
                Some(json!({"confirm":confirm,"preview_token":preview_token})),
                None,
            ),
            Self::BatchPreview { ids } => {
                if ids.is_empty() {
                    return Err(ForwardError::new("INVALID_DATASET_ID", "批量数据集ID不能为空"));
                }
                for id in ids {
                    dataset_id(id)?;
                }
                (
                    "/api/v1/batch-deletions/preview".to_owned(),
                    Method::POST,
                    Some(json!({"cube_ids": ids})),
                    None,
                )
            }
            Self::BatchDelete { ids, confirm, preview_token } => {
                if ids.is_empty() {
                    return Err(ForwardError::new("INVALID_DATASET_ID", "批量数据集ID不能为空"));
                }
                for id in ids {
                    dataset_id(id)?;
                }
                (
                    "/api/v1/batch-deletions/delete".to_owned(),
                    Method::POST,
                    Some(json!({"cube_ids": ids, "confirm": confirm, "preview_token": preview_token})),
                    None,
                )
            }
            Self::Preview { id, band, .. } => (
                format!("/api/v1/datasets/{}/preview", dataset_id(id)?),
                Method::GET,
                None,
                *band,
            ),
            Self::Band { id, band, region } => (
                format!("/api/v1/datasets/{}/band/{band}", dataset_id(id)?),
                Method::POST,
                Some(region.body()),
                None,
            ),
            Self::Region { id, region } => (
                format!("/api/v1/datasets/{}/region", dataset_id(id)?),
                Method::POST,
                Some(region.body()),
                None,
            ),
            Self::SpectraMean { id, region } => (
                format!("/api/v1/datasets/{}/spectra/mean", dataset_id(id)?),
                Method::POST,
                Some(region.body()),
                None,
            ),
        };
        let mut url = Url::parse("http://127.0.0.1/")
            .map_err(|_| ForwardError::new("TRANSPORT", "本机地址构造失败"))?;
        if port == 0 || url.set_port(Some(port)).is_err() {
            return Err(ForwardError::new("TRANSPORT", "握手端口非法"));
        }
        url.set_path(&path);
        if let Self::Catalog { limit, offset } = self {
            url.query_pairs_mut()
                .append_pair("limit", &limit.to_string())
                .append_pair("offset", &offset.to_string());
        }
        if let Some(band) = band {
            url.query_pairs_mut().append_pair("band", &band.to_string());
        }
        if let Self::Preview {
            bands,
            stretch,
            size,
            ..
        } = self
        {
            for (key, value) in [("bands", bands), ("stretch", stretch), ("size", size)] {
                if let Some(value) = value {
                    url.query_pairs_mut().append_pair(key, value);
                }
            }
        }
        Ok((url, method, body))
    }
}

pub fn forward(identity: &Handshake, request: &DatasetRequest) -> Result<Value, ForwardError> {
    let (url, method, body) = request.destination(identity.port)?;
    let client = crate::http_client::shared("domain-short", || Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_millis(500))
        .timeout(Duration::from_secs(30)))
        .map_err(|_| ForwardError::new("TRANSPORT", "本机请求初始化失败"))?;
    let mut outgoing = client.request(method, url).bearer_auth(identity.token());
    if let Some(body) = body {
        outgoing = outgoing.json(&body);
    }
    if matches!(request, DatasetRequest::Relink { .. } | DatasetRequest::ImportReceipt { .. }
        | DatasetRequest::BandQuality { .. }) {
        outgoing = outgoing.timeout(Duration::from_secs(600));
    }
    let response = outgoing
        .send()
        .map_err(|_| ForwardError::new("TRANSPORT", "数据引擎请求失败或超时"))?;
    // Identity is checked before status and body, including errors and redirects.
    let header = |key| response.headers().get(key).and_then(|v| v.to_str().ok());
    if header("X-SpectrumAgent-Boot-Id") != Some(identity.boot_id.as_str())
        || header("X-SpectrumAgent-Pid") != Some(identity.pid.to_string().as_str())
    {
        return Err(ForwardError::new(
            "DATASET_IDENTITY_MISMATCH",
            "数据响应与本代引擎身份不匹配",
        ));
    }
    if response
        .content_length()
        .is_some_and(|n| n > MAX_RESPONSE_BYTES)
    {
        return Err(ForwardError::new(
            "RESPONSE_TOO_LARGE",
            "数据响应超过8MiB上限",
        ));
    }
    let status = response.status();
    let mut bytes = Vec::new();
    response
        .take(MAX_RESPONSE_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| ForwardError::new("TRANSPORT", "读取数据响应失败"))?;
    if bytes.len() as u64 > MAX_RESPONSE_BYTES {
        return Err(ForwardError::new(
            "RESPONSE_TOO_LARGE",
            "数据响应超过8MiB上限",
        ));
    }
    if bytes
        .windows(identity.token().len())
        .any(|slice| slice == identity.token().as_bytes())
    {
        return Err(ForwardError::new(
            "SENSITIVE_RESPONSE",
            "数据响应包含敏感身份信息，已拒绝转发",
        ));
    }
    let value: Value = serde_json::from_slice(&bytes)
        .map_err(|_| ForwardError::new("INVALID_BODY", "数据响应不是有效JSON"))?;
    // JSON escapes must not let a reflected credential cross the bridge either.
    let canonical = serde_json::to_vec(&value)
        .map_err(|_| ForwardError::new("INVALID_BODY", "数据响应无法序列化"))?;
    if canonical
        .windows(identity.token().len())
        .any(|slice| slice == identity.token().as_bytes())
    {
        return Err(ForwardError::new(
            "SENSITIVE_RESPONSE",
            "数据响应包含敏感身份信息，已拒绝转发",
        ));
    }
    if !status.is_success() {
        return Err(serde_json::from_value(value)
            .unwrap_or_else(|_| ForwardError::new("HTTP_ERROR", "数据引擎返回错误")));
    }
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::{self, Write},
        net::TcpListener,
        thread,
        time::Instant,
    };

    fn exchange(
        status: &str,
        headers: &str,
        body: Vec<u8>,
        length: Option<u64>,
    ) -> Result<Result<Value, ForwardError>, Box<dyn std::error::Error>> {
        let listener = TcpListener::bind(("127.0.0.1", 0))?;
        let port = listener.local_addr()?.port();
        listener.set_nonblocking(true)?;
        let identity = crate::handshake::parse(&serde_json::to_vec(&json!({
            "boot_id":"1234abcd","pid":123,"port":port,
            "token":"0123456789abcdef0123456789abcdef","protocol":1,"version":"0.1.0",
            "process_created_at":"2026-10-19T00:00:00.000Z","started_at":"2026-10-19T00:00:00.000Z"
        }))?)?;
        let mut response = format!("HTTP/1.1 {status}\r\nConnection: close\r\n{headers}");
        if let Some(length) = length {
            response.push_str(&format!("Content-Length: {length}\r\n"));
        }
        response.push_str("\r\n");
        let server = thread::spawn(move || -> io::Result<()> {
            let deadline = Instant::now() + Duration::from_secs(5);
            let mut socket = loop {
                match listener.accept() {
                    Ok((socket, _)) => break socket,
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                        if Instant::now() >= deadline {
                            return Err(io::Error::new(
                                io::ErrorKind::TimedOut,
                                "stub server: accept timeout",
                            ));
                        }
                        thread::sleep(Duration::from_millis(2));
                    }
                    Err(error) => return Err(error),
                }
            };
            socket.set_nonblocking(false)?;
            socket.set_read_timeout(Some(Duration::from_secs(3)))?;
            let mut incoming = Vec::new();
            let mut buffer = [0u8; 1024];
            while !incoming.windows(4).any(|part| part == b"\r\n\r\n") {
                let n = socket.read(&mut buffer)?;
                if n == 0 || incoming.len() > 16384 {
                    return Err(io::Error::other("invalid request"));
                }
                incoming.extend_from_slice(&buffer[..n]);
            }
            let incoming = String::from_utf8_lossy(&incoming);
            assert!(incoming.starts_with(
                "GET /api/v1/datasets/00000000-0000-0000-0000-000000000001/preview?band=0 HTTP/1.1"
            ));
            assert!(
                incoming
                    .to_ascii_lowercase()
                    .contains("authorization: bearer ")
            );
            socket.write_all(response.as_bytes())?;
            // The bounded reader may close deliberately before this finishes.
            let _ = socket.write_all(&body);
            Ok(())
        });
        let result = forward(
            &identity,
            &DatasetRequest::Preview {
                id: "00000000-0000-0000-0000-000000000001".into(),
                band: Some(0),
                bands: None,
                stretch: None,
                size: None,
            },
        );
        server
            .join()
            .map_err(|_| io::Error::other("stub thread failed"))??;
        Ok(result)
    }

    const IDENTITY: &str = "X-SpectrumAgent-Boot-Id: 1234abcd\r\nX-SpectrumAgent-Pid: 123\r\n";

    #[test]
    fn preview_legacy_url_is_unchanged_and_optional_fields_allow_rgb_without_band()
    -> Result<(), Box<dyn std::error::Error>> {
        let id = "00000000-0000-0000-0000-000000000001";
        let legacy: DatasetRequest =
            serde_json::from_value(json!({"op":"preview","id":id,"band":0}))?;
        let (url, method, body) = legacy.destination(4321)?;
        assert_eq!(
            url.as_str(),
            format!("http://127.0.0.1:4321/api/v1/datasets/{id}/preview?band=0")
        );
        assert_eq!(method, Method::GET);
        assert!(body.is_none());
        let rgb: DatasetRequest = serde_json::from_value(
            json!({"op":"preview","id":id,"bands":"auto","stretch":"none","size":"full"}),
        )?;
        let (url, _, _) = rgb.destination(4321)?;
        assert_eq!(url.query(), Some("bands=auto&stretch=none&size=full"));
        for bad in [
            json!({"op":"preview","id":id,"band":-1}),
            json!({"op":"preview","id":id,"path":"/health"}),
        ] {
            assert!(serde_json::from_value::<DatasetRequest>(bad).is_err());
        }
        Ok(())
    }

    #[test]
    fn response_identity_precedes_status_and_body() -> Result<(), Box<dyn std::error::Error>> {
        for headers in [
            "",
            "X-SpectrumAgent-Boot-Id: deadbeef\r\nX-SpectrumAgent-Pid: 123\r\n",
            "X-SpectrumAgent-Boot-Id: 1234abcd\r\nX-SpectrumAgent-Pid: abc\r\n",
        ] {
            let result = exchange("500 Error", headers, b"not json".to_vec(), Some(8))?;
            assert_eq!(
                result.err().map(|e| e.error),
                Some("DATASET_IDENTITY_MISMATCH".into())
            );
        }
        let value = exchange(
            "200 OK",
            "x-sPectrumAgent-bOoT-iD: 1234abcd\r\nx-spectrumagent-pid: 123\r\n",
            b"{\"ok\":true}".to_vec(),
            Some(11),
        )??;
        assert_eq!(value, json!({"ok":true}));
        Ok(())
    }

    #[test]
    fn declared_and_streaming_response_limits_are_enforced()
    -> Result<(), Box<dyn std::error::Error>> {
        for length in [Some(MAX_RESPONSE_BYTES + 1), None] {
            let body = if length.is_none() {
                vec![b' '; (MAX_RESPONSE_BYTES + 1) as usize]
            } else {
                Vec::new()
            };
            let result = exchange("200 OK", IDENTITY, body, length)?;
            assert_eq!(
                result.err().map(|e| e.error),
                Some("RESPONSE_TOO_LARGE".into())
            );
        }
        Ok(())
    }

    #[test]
    fn redirects_are_not_followed_and_sensitive_bodies_never_leave_rust()
    -> Result<(), Box<dyn std::error::Error>> {
        let result = exchange(
            "307 Redirect",
            &format!("{IDENTITY}Location: http://127.0.0.1:1/forbidden\r\n"),
            b"{}".to_vec(),
            Some(2),
        )?;
        assert_eq!(result.err().map(|e| e.error), Some("HTTP_ERROR".into()));
        let result = exchange(
            "200 OK",
            IDENTITY,
            b"\"0123456789abcdef0123456789abcdef\"".to_vec(),
            Some(34),
        )?;
        let error = result
            .err()
            .ok_or_else(|| io::Error::other("expected sensitive rejection"))?;
        assert_eq!(error.error, "SENSITIVE_RESPONSE");
        assert!(!serde_json::to_string(&error)?.contains("0123456789abcdef"));
        let escaped = format!(
            "\"{}\"",
            "0123456789abcdef0123456789abcdef"
                .chars()
                .map(|c| format!("\\u{:04x}", c as u32))
                .collect::<String>()
        )
        .into_bytes();
        let length = escaped.len() as u64;
        let error = exchange("200 OK", IDENTITY, escaped, Some(length))?
            .err()
            .ok_or_else(|| io::Error::other("expected escaped credential rejection"))?;
        assert_eq!(error.error, "SENSITIVE_RESPONSE");
        Ok(())
    }

    #[test]
    fn structured_sidecar_errors_are_preserved_after_identity_validation()
    -> Result<(), Box<dyn std::error::Error>> {
        let body =
            br#"{"error":"FILE_NOT_FOUND","detail":"source missing","context":{"path":"C:/data"}}"#
                .to_vec();
        let length = body.len() as u64;
        let error = exchange("400 Bad Request", IDENTITY, body, Some(length))?
            .err()
            .ok_or_else(|| io::Error::other("expected error"))?;
        assert_eq!(error.error, "FILE_NOT_FOUND");
        assert_eq!(error.context["path"], "C:/data");
        Ok(())
    }

    #[test]
    fn targeted_dataset_requests() -> Result<(), Box<dyn std::error::Error>> {
        let id = "00000000-0000-0000-0000-000000000001";
        let open = json!({"op":"open","id":id});
        let request: DatasetRequest = serde_json::from_value(open.clone())?;
        let (url, method, body) = request.destination(4321)?;
        assert_eq!(url.path(), format!("/api/v1/datasets/{id}/open"));
        assert_eq!(method, Method::GET);
        assert!(body.is_none());
        reject_extra(open);
        let import = json!({"op":"import_receipt","path":"D:/images","raw":true,"project_id":id});
        let request: DatasetRequest = serde_json::from_value(import.clone())?;
        let (url, method, body) = request.destination(4321)?;
        assert_eq!(url.path(), "/api/v1/datasets/import/receipt");
        assert_eq!(method, Method::POST);
        assert_eq!(body, Some(json!({"path":"D:/images","raw":true,"project_id":id})));
        reject_extra(import);
        Ok(())
    }

    #[test]
    fn catalog_contract() -> Result<(), Box<dyn std::error::Error>> {
        let value = json!({"op":"catalog","limit":20,"offset":40});
        let request: DatasetRequest = serde_json::from_value(value.clone())?;
        let (url, method, body) = request.destination(4321)?;
        assert_eq!(url.path(), "/api/v1/datasets/catalog");
        assert_eq!(url.query(), Some("limit=20&offset=40"));
        assert_eq!(method, Method::GET);
        assert!(body.is_none());
        reject_extra(value);
        Ok(())
    }

    fn reject_extra(mut value: Value) {
        value["method"] = json!("DELETE");
        assert!(serde_json::from_value::<DatasetRequest>(value).is_err());
    }

    #[test]
    fn delete_preview_contract() -> Result<(), Box<dyn std::error::Error>> {
        let id = "00000000-0000-0000-0000-000000000001";
        let value = json!({"op":"delete_preview","id":id});
        let request: DatasetRequest = serde_json::from_value(value.clone())?;
        let (url, method, body) = request.destination(4321)?;
        assert_eq!(url.path(), format!("/api/v1/datasets/{id}/delete/preview"));
        assert_eq!(method, Method::GET);
        assert!(body.is_none());
        reject_extra(value);
        Ok(())
    }

    #[test]
    fn delete_contract() -> Result<(), Box<dyn std::error::Error>> {
        let id = "00000000-0000-0000-0000-000000000001";
        let value = json!({"op":"delete","id":id,"confirm":true,"preview_token":"signed-preview"});
        let request: DatasetRequest = serde_json::from_value(value.clone())?;
        let (url, method, body) = request.destination(4321)?;
        assert_eq!(url.path(), format!("/api/v1/datasets/{id}/delete"));
        assert_eq!(method, Method::POST);
        assert_eq!(
            body,
            Some(json!({"confirm":true,"preview_token":"signed-preview"}))
        );
        reject_extra(value);
        assert!(
            serde_json::from_value::<DatasetRequest>(json!({"op":"delete","id":id,"confirm":true}))
                .is_err()
        );
        assert!(
            serde_json::from_value::<DatasetRequest>(
                json!({"op":"delete","id":id,"confirm":1,"preview_token":"x"})
            )
            .is_err()
        );
        Ok(())
    }

    #[test]
    fn retired_recycle_ops_are_rejected() {
        // Permanent deletion has no recycle bin: the two retired IPC operations
        // must not silently deserialize into a different, still-live operation.
        for value in [
            json!({"op":"recycle_list"}),
            json!({"op":"restore","deletion_id":"00000000-0000-0000-0000-000000000001","confirm":true}),
        ] {
            assert!(
                serde_json::from_value::<DatasetRequest>(value.clone()).is_err(),
                "retired operation accepted: {value}"
            );
        }
    }

    #[test]
    fn relink_contract() -> Result<(), Box<dyn std::error::Error>> {
        let id = "fa78abe1-d4fc-4b77-a6c8-000000000001";
        let mut value = json!({"op":"relink","path":"C:/moved","project_id":id,"cube_ids":[id],"directory":true});
        reject_extra(value.clone());
        let request: DatasetRequest = serde_json::from_value(value.clone())?;
        let (url, method, body) = request.destination(4111)?;
        assert_eq!(url.path(), "/api/v1/datasets/relink");
        assert_eq!(method, Method::POST);
        let payload = body.unwrap();
        assert!(payload["preview_token"].is_null());
        assert_eq!(payload["accept_partial"], false);
        value["cube_ids"] = json!(["../cube"]);
        assert!(serde_json::from_value::<DatasetRequest>(value)?.destination(4111).is_err());
        Ok(())
    }

    #[test]
    fn import_confirmation_defaults_false() -> Result<(), Box<dyn std::error::Error>> {
        for confirmed in [None, Some(true)] {
            let mut value = json!({"op":"import","path":"C:/data"});
            if let Some(confirmed) = confirmed {
                value["confirm_new"] = json!(confirmed);
            }
            let request: DatasetRequest = serde_json::from_value(value.clone())?;
            let (_, method, body) = request.destination(4321)?;
            assert_eq!(method, Method::POST);
            assert_eq!(
                body,
                Some(
                    json!({"path":"C:/data","raw":false,"data_path":null,"confirm_new":confirmed.unwrap_or(false)})
                )
            );
            reject_extra(value);
        }
        let project_id = "00000000-0000-0000-0000-000000000001";
        let scoped: DatasetRequest = serde_json::from_value(json!({"op":"import","path":"C:/data","project_id":project_id}))?;
        let (_, _, body) = scoped.destination(4321)?;
        assert_eq!(body, Some(json!({"path":"C:/data","raw":false,"data_path":null,"confirm_new":false,"project_id":project_id})));
        let invalid: DatasetRequest = serde_json::from_value(json!({"op":"import","path":"C:/data","project_id":"../project"}))?;
        assert!(invalid.destination(4321).is_err());
        Ok(())
    }

    #[test]
    fn no_generic_host_port_path_or_method_can_be_deserialized() {
        for value in [
            json!({"op":"proxy","url":"https://example.com/"}),
            json!({"op":"import","path":"C:/data","url":"http://127.0.0.1/other"}),
            json!({"op":"get","id":"../../health"}),
            json!({"op":"get","id":"http://example.com/"}),
        ] {
            if let Ok(request) = serde_json::from_value::<DatasetRequest>(value) {
                assert!(request.destination(1234).is_err());
            }
        }
    }

    #[test]
    fn all_operations_use_the_handshake_port_and_fixed_namespace() -> Result<(), ForwardError> {
        let id = "00000000-0000-0000-0000-000000000001";
        for request in [
            json!({"op":"import","path":"C:/data"}),
            json!({"op":"get","id":id}),
            json!({"op":"preview","id":id,"band":0}),
            json!({"op":"band","id":id,"band":1,"region":{"l0":0,"l1":1,"s0":0,"s1":1}}),
            json!({"op":"region","id":id,"region":{"l0":0,"l1":1,"s0":0,"s1":1}}),
            json!({"op":"spectra_mean","id":id,"region":{"l0":0,"l1":1,"s0":0,"s1":1}}),
        ] {
            let request: DatasetRequest = serde_json::from_value(request)
                .map_err(|_| ForwardError::new("TEST", "请求解析失败"))?;
            let (url, method, _) = request.destination(4321)?;
            assert_eq!(url.host_str(), Some("127.0.0.1"));
            assert_eq!(url.port(), Some(4321));
            assert!(url.path().starts_with("/api/v1/datasets/"));
            assert!(method == Method::GET || method == Method::POST);
        }
        Ok(())
    }

    #[test]
    fn spectra_mean_has_fixed_post_path_typed_region_and_uuid_guard()
    -> Result<(), Box<dyn std::error::Error>> {
        let id = "00000000-0000-0000-0000-000000000001";
        let request: DatasetRequest = serde_json::from_value(json!({"op":"spectra_mean","id":id,
            "region":{"l0":2,"l1":3,"s0":4,"s1":5}}))?;
        let (url, method, body) = request.destination(4321)?;
        assert_eq!(url.path(), format!("/api/v1/datasets/{id}/spectra/mean"));
        assert_eq!(method, Method::POST);
        assert_eq!(body, Some(json!({"l0":2,"l1":3,"s0":4,"s1":5,"raw":null})));
        assert!(url.query().is_none());
        let invalid: DatasetRequest =
            serde_json::from_value(json!({"op":"spectra_mean","id":"../health",
            "region":{"l0":0,"l1":1,"s0":0,"s1":1}}))?;
        assert_eq!(
            invalid.destination(4321).err().map(|error| error.error),
            Some("INVALID_DATASET_ID".into())
        );
        assert!(
            serde_json::from_value::<DatasetRequest>(json!({"op":"spectra_mean","id":id,
            "region":{"l0":0,"l1":1,"s0":0,"s1":1,"url":"/health"}}))
            .is_err()
        );
        Ok(())
    }

    #[test]
    fn batch_preview_contract() -> Result<(), Box<dyn std::error::Error>> {
        let ids = vec!["00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"];
        let value = json!({"op":"batch_preview", "ids":ids});
        let request: DatasetRequest = serde_json::from_value(value.clone())?;
        let (url, method, body) = request.destination(4321)?;
        assert_eq!(url.path(), "/api/v1/batch-deletions/preview");
        assert_eq!(url.host_str(), Some("127.0.0.1"));
        assert_eq!(url.port(), Some(4321));
        assert_eq!(method, Method::POST);
        assert_eq!(body, Some(json!({"cube_ids":ids})));
        reject_extra(value);
        assert!(serde_json::from_value::<DatasetRequest>(json!({"op":"batch_preview"})).is_err());
        for invalid in [json!([]), json!([ids[0], "../health"])] {
            let request: DatasetRequest = serde_json::from_value(json!({"op":"batch_preview", "ids":invalid}))?;
            assert_eq!(request.destination(4321).err().map(|e| e.error), Some("INVALID_DATASET_ID".into()));
        }
        Ok(())
    }





    #[test]
    fn version_bindings_operation_is_removed() -> Result<(), Box<dyn std::error::Error>> {
        let value = json!({"op":"version_bindings","version_id":"00000000-0000-0000-0000-000000000001"});
        assert!(serde_json::from_value::<DatasetRequest>(value).is_err());
        Ok(())
    }

    #[test]
    fn batch_delete_contract() -> Result<(), Box<dyn std::error::Error>> {
        let ids = vec!["00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"];
        let value = json!({"op":"batch_delete", "ids":ids, "confirm":true, "preview_token":"signed-preview"});
        let request: DatasetRequest = serde_json::from_value(value.clone())?;
        let (url, method, body) = request.destination(4321)?;
        assert_eq!(url.path(), "/api/v1/batch-deletions/delete");
        assert_eq!(method, Method::POST);
        assert_eq!(body, Some(json!({"cube_ids":ids, "confirm":true, "preview_token":"signed-preview"})));
        reject_extra(value.clone());
        for missing in ["ids", "confirm", "preview_token"] {
            let mut invalid = value.clone();
            invalid.as_object_mut().ok_or("expected object")?.remove(missing);
            assert!(serde_json::from_value::<DatasetRequest>(invalid).is_err());
        }
        for invalid in [json!([]), json!([ids[0], "../health"])] {
            let request: DatasetRequest = serde_json::from_value(json!({"op":"batch_delete", "ids":invalid,
                "confirm":true, "preview_token":"signed-preview"}))?;
            assert_eq!(request.destination(4321).err().map(|e| e.error), Some("INVALID_DATASET_ID".into()));
        }
        assert!(serde_json::from_value::<DatasetRequest>(json!({"op":"batch_delete", "ids":ids,
            "confirm":"true", "preview_token":"signed-preview"})).is_err());
        Ok(())
    }




    #[test]
    fn removed_version_operations_cannot_be_deserialized() {
        for op in ["version_list","training_set_list","training_set_preview","training_set_confirm","training_set_members"] {
            assert!(serde_json::from_value::<DatasetRequest>(json!({"op":op})).is_err());
        }
    }

}
