use base64::Engine;
use russh::client;
use russh::keys::{HashAlg, PublicKeyOrCertificate};
use russh::{ChannelMsg, Disconnect};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs;
use std::io::{Cursor, Write};
use std::net::Ipv4Addr;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tauri::Manager;
use zip::write::SimpleFileOptions;

use crate::discovery;

const SCRIPT: &str = include_str!("../../../installer/remote.py");
const DEFAULT_PASSWORD: &str = "snapmaker";

#[derive(Clone)]
struct HostVerifier {
    expected: Option<String>,
    seen: Arc<Mutex<Option<String>>>,
}

impl client::Handler for HostVerifier {
    type Error = russh::Error;

    async fn check_server_key(&mut self, key: &PublicKeyOrCertificate) -> Result<bool, Self::Error> {
        let fingerprint = key.public_key().fingerprint(HashAlg::Sha256).to_string();
        if let Ok(mut seen) = self.seen.lock() {
            *seen = Some(fingerprint.clone());
        }
        Ok(self.expected.as_ref().is_none_or(|expected| expected == &fingerprint))
    }
}

#[derive(Serialize)]
pub struct HostKeyStatus {
    fingerprint: String,
    trusted: bool,
    changed: bool,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SshCredentials {
    pub use_default: bool,
    pub username: Option<String>,
    pub password: Option<String>,
}

fn trusted_path(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    Ok(app.path().app_config_dir().map_err(|e| e.to_string())?.join("ssh_hosts.json"))
}

fn trusted_keys(app: &tauri::AppHandle) -> Result<BTreeMap<String, String>, String> {
    let path = trusted_path(app)?;
    match fs::symlink_metadata(&path) {
        Ok(meta) if !meta.is_file() || meta.file_type().is_symlink() => return Err("ssh.trustStore".into()),
        Ok(_) => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(BTreeMap::new()),
        Err(_) => return Err("ssh.trustStore".into()),
    }
    let bytes = fs::read(path).map_err(|_| "ssh.trustStore")?;
    serde_json::from_slice(&bytes).map_err(|_| "ssh.trustStore".into())
}

fn save_trusted(app: &tauri::AppHandle, saved: &BTreeMap<String, String>) -> Result<(), String> {
    let path = trusted_path(app)?;
    fs::create_dir_all(path.parent().ok_or("ssh.unavailable")?).map_err(|_| "ssh.unavailable")?;
    let temp = path.with_extension("tmp");
    fs::write(&temp, serde_json::to_vec(saved).map_err(|_| "ssh.unavailable")?)
        .map_err(|_| "ssh.unavailable")?;
    #[cfg(unix)] {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&temp, fs::Permissions::from_mode(0o600))
            .map_err(|_| "ssh.unavailable")?;
    }
    fs::rename(temp, path).map_err(|_| "ssh.unavailable".to_string())
}

fn key_id(printer: &discovery::Printer) -> String {
    printer.serial.as_ref().map(|sn| format!("u1:{sn}"))
        .unwrap_or_else(|| format!("ip:{}", printer.ip))
}

fn verify_device(ip: &str, serial: Option<&str>) -> Result<discovery::Printer, String> {
    let ip_addr: Ipv4Addr = ip.parse().map_err(|_| "native.005".to_string())?;
    if !ip_addr.is_private() || ip_addr.is_loopback() || ip_addr.is_unspecified() || ip_addr.is_broadcast() {
        return Err("native.006".into());
    }
    let printer = discovery::verify(ip)?;
    if serial.is_some_and(|sn| printer.serial.as_deref() != Some(sn)) {
        return Err("native.013".into());
    }
    Ok(printer)
}

async fn connect(ip: &str, expected: Option<String>) -> Result<(client::Handle<HostVerifier>, String), String> {
    let seen = Arc::new(Mutex::new(None));
    let handler = HostVerifier { expected, seen: seen.clone() };
    let config = Arc::new(client::Config {
        inactivity_timeout: Some(Duration::from_secs(35)),
        keepalive_interval: Some(Duration::from_secs(10)),
        ..Default::default()
    });
    let address = (ip.parse::<Ipv4Addr>().map_err(|_| "native.005".to_string())?, 22);
    let handle = tokio::time::timeout(Duration::from_secs(8), client::connect(config, address, handler))
        .await.map_err(|_| "ssh.timeout".to_string())?
        .map_err(|_| "ssh.unreachable".to_string())?;
    let fingerprint = seen.lock().map_err(|_| "ssh.unavailable".to_string())?
        .clone().ok_or("ssh.unavailable")?;
    Ok((handle, fingerprint))
}

pub async fn host_key(app: tauri::AppHandle, ip: String, serial: Option<String>) -> Result<HostKeyStatus, String> {
    let printer = tokio::task::spawn_blocking(move || verify_device(&ip, serial.as_deref()))
        .await.map_err(|_| "ssh.unavailable".to_string())??;
    let stored = trusted_keys(&app)?.get(&key_id(&printer)).cloned();
    let (handle, fingerprint) = connect(&printer.ip, None).await?;
    let _ = handle.disconnect(Disconnect::ByApplication, "", "English").await;
    Ok(HostKeyStatus {
        trusted: stored.as_ref() == Some(&fingerprint),
        changed: stored.as_ref().is_some_and(|old| old != &fingerprint),
        fingerprint,
    })
}

pub async fn trust_host(app: tauri::AppHandle, ip: String, serial: Option<String>, fingerprint: String) -> Result<(), String> {
    let printer = tokio::task::spawn_blocking(move || verify_device(&ip, serial.as_deref()))
        .await.map_err(|_| "ssh.unavailable".to_string())??;
    let identity = key_id(&printer);
    let mut saved = trusted_keys(&app)?;
    if saved.get(&identity).is_some_and(|old| old != &fingerprint) {
        return Err("ssh.changed".into());
    }
    let (handle, actual) = connect(&printer.ip, None).await?;
    let _ = handle.disconnect(Disconnect::ByApplication, "", "English").await;
    if actual != fingerprint || !fingerprint.starts_with("SHA256:") {
        return Err("ssh.changed".into());
    }
    saved.insert(identity, fingerprint);
    save_trusted(&app, &saved)
}

pub async fn forget_host(app: tauri::AppHandle, ip: String, serial: Option<String>) -> Result<(), String> {
    let printer = tokio::task::spawn_blocking(move || verify_device(&ip, serial.as_deref()))
        .await.map_err(|_| "ssh.unavailable".to_string())??;
    let mut saved = trusted_keys(&app)?;
    saved.remove(&key_id(&printer));
    save_trusted(&app, &saved)
}

fn add_file(archive: &mut zip::ZipWriter<Cursor<Vec<u8>>>, name: &str, bytes: &[u8]) -> Result<(), String> {
    archive.start_file(name, SimpleFileOptions::default().compression_method(zip::CompressionMethod::Deflated))
        .map_err(|_| "ssh.package")?;
    archive.write_all(bytes).map_err(|_| "ssh.package".into())
}

fn package() -> Result<Vec<u8>, String> {
    let mut archive = zip::ZipWriter::new(Cursor::new(Vec::new()));
    let files: &[(&str, &[u8])] = &[
        ("studio/index.html", include_bytes!("../../../studio/index.html")),
        ("studio/app.js", include_bytes!("../../../studio/app.js")),
        ("studio/style.css", include_bytes!("../../../studio/style.css")),
        ("studio/i18n.js", include_bytes!("../../../studio/i18n.js")),
        ("studio/locales/bundle.js", include_bytes!("../../../studio/locales/bundle.js")),
        ("studio/locales/pl.json", include_bytes!("../../../studio/locales/pl.json")),
        ("studio/locales/en.json", include_bytes!("../../../studio/locales/en.json")),
        ("studio/acoustic-reference.js", include_bytes!("../../../studio/acoustic-reference.js")),
        ("studio/acoustic-strings.js", include_bytes!("../../../studio/acoustic-strings.js")),
        ("studio/acoustic-model.js", include_bytes!("../../../studio/acoustic-model.js")),
        ("studio/acoustic-ui.js", include_bytes!("../../../studio/acoustic-ui.js")),
        ("studio/acoustic.css", include_bytes!("../../../studio/acoustic.css")),
        ("studio/assets/u1.webp", include_bytes!("../../../studio/assets/u1.webp")),
        ("studio/assets/mascot-mini.webp", include_bytes!("../../../studio/assets/mascot-mini.webp")),
        ("studio/assets/app-icon.png", include_bytes!("../../../studio/assets/app-icon.png")),
        ("snapphonic/__init__.py", include_bytes!("../../../printer/snapphonic_init.py")),
        ("snapphonic/serve.py", include_bytes!("../../../snapphonic/serve.py")),
        ("snapphonic/library.py", include_bytes!("../../../snapphonic/library.py")),
        ("snapphonic/calibration_status.py", include_bytes!("../../../snapphonic/calibration_status.py")),
        ("snapphonic/session.py", include_bytes!("../../../snapphonic/session.py")),
        ("snapphonic/engine.py", include_bytes!("../../../snapphonic/engine.py")),
        ("snapphonic/profile_builder.py", include_bytes!("../../../snapphonic/profile_builder.py")),
        ("snapphonic/spectrum.py", include_bytes!("../../../snapphonic/spectrum.py")),
        ("snapphonic/acoustic_probe.py", include_bytes!("../../../snapphonic/acoustic_probe.py")),
        ("snapphonic/acoustic.py", include_bytes!("../../../snapphonic/acoustic.py")),
        ("snapphonic/combination.py", include_bytes!("../../../snapphonic/combination.py")),
        ("snapphonic/acoustic_reference.json", include_bytes!("../../../snapphonic/acoustic_reference.json")),
        ("snapphonic/loudness_reference.json", include_bytes!("../../../snapphonic/loudness_reference.json")),
        ("snapphonic/loudness.py", include_bytes!("../../../snapphonic/loudness.py")),
        ("snapphonic/manual_map.py", include_bytes!("../../../snapphonic/manual_map.py")),
        ("snapphonic/tuner.py", include_bytes!("../../../snapphonic/tuner.py")),
        ("snapphonic/klipper_shaper.py", include_bytes!("../../../klipper/snapphonic_shaper.py")),
        ("snapphonic/playback.py", include_bytes!("../../../snapphonic/playback.py")),
        ("prototype/__init__.py", include_bytes!("../../../printer/prototype_init.py")),
        ("prototype/waveform.py", include_bytes!("../../../prototype/waveform.py")),
        ("tools/manual_keyboard.py", include_bytes!("../../../tools/manual_keyboard.py")),
        ("tools/manual_keyboard.html", include_bytes!("../../../tools/manual_keyboard.html")),
        ("snapphonic/version.json", include_bytes!("../../../printer/version.json")),
    ];
    for (name, contents) in files {
        add_file(&mut archive, name, contents)?;
    }
    Ok(archive.finish().map_err(|_| "ssh.package")?.into_inner())
}

pub async fn manage(app: tauri::AppHandle, ip: String, serial: Option<String>, credentials: SshCredentials, action: String) -> Result<serde_json::Value, String> {
    manage_inner(app, ip, serial, credentials, action, None).await
}

pub async fn calibration(app: tauri::AppHandle, ip: String, serial: Option<String>, action: String, bed_clear: bool) -> Result<serde_json::Value, String> {
    if !matches!(action.as_str(), "calibration_start" | "calibration_resume" | "calibration_stop" | "calibration_ping") {
        return Err("ssh.action".into());
    }
    let payload = if matches!(action.as_str(), "calibration_start" | "calibration_resume") {
        if !bed_clear { return Err("music.clearBed".into()); }
        Some(br#"{"bed_clear":true}"#.to_vec())
    } else { None };
    manage_inner(app, ip, serial,
        SshCredentials { use_default: true, username: None, password: None },
        action, payload).await
}

pub async fn play(app: tauri::AppHandle, ip: String, serial: Option<String>, song: serde_json::Value, bed_clear: bool) -> Result<serde_json::Value, String> {
    if !bed_clear {
        return Err("music.clearBed".into());
    }
    let payload = serde_json::to_vec(&serde_json::json!({"song":song,"bed_clear":true}))
        .map_err(|_| "music.invalid".to_string())?;
    if payload.len() > 1_000_000 {
        return Err("music.invalid".into());
    }
    manage_inner(app, ip, serial,
        SshCredentials { use_default: true, username: None, password: None },
        "music_play".into(), Some(payload)).await
}

pub async fn moments(app: tauri::AppHandle, ip: String, serial: Option<String>, settings: Option<serde_json::Value>) -> Result<serde_json::Value, String> {
    let payload = settings.map(|s| serde_json::to_vec(&s)).transpose().map_err(|_| "moments.saveFailed")?;
    if payload.as_ref().is_some_and(|p| p.len() > 2_000_000) {
        return Err("moments.saveFailed".into());
    }
    manage_inner(app, ip, serial,
        SshCredentials { use_default: true, username: None, password: None },
        "moments".into(), payload).await
}

async fn manage_inner(app: tauri::AppHandle, ip: String, serial: Option<String>, credentials: SshCredentials, action: String, payload: Option<Vec<u8>>) -> Result<serde_json::Value, String> {
    if !["inspect", "install", "uninstall", "start", "restart", "calibration", "calibration_start", "calibration_resume", "calibration_stop", "calibration_ping", "session_start", "session_ping", "session_stop", "session_status", "music_play", "music_status", "music_stop", "acoustic", "moments"].contains(&action.as_str()) {
        return Err("ssh.action".into());
    }
    let printer = tokio::task::spawn_blocking(move || verify_device(&ip, serial.as_deref()))
        .await.map_err(|_| "ssh.unavailable".to_string())??;
    let fingerprint = trusted_keys(&app)?.get(&key_id(&printer)).cloned()
        .ok_or("ssh.untrusted")?;
    let user = if credentials.use_default { "lava".to_string() }
        else { credentials.username.unwrap_or_default() };
    let password = if credentials.use_default { DEFAULT_PASSWORD.to_string() }
        else { credentials.password.unwrap_or_default() };
    if user != "lava" || password.is_empty() || password.len() > 256 {
        return Err("ssh.credentials".into());
    }
    let (mut handle, _) = connect(&printer.ip, Some(fingerprint)).await
        .map_err(|_| "ssh.untrusted".to_string())?;
    let auth = handle.authenticate_password(user, password).await
        .map_err(|_| "ssh.login".to_string())?;
    if !auth.success() {
        return Err("ssh.login".into());
    }
    let archive = match action.as_str() {
        "install" => package()?,
        _ => Vec::new(),
    };
    let digest = if archive.is_empty() { String::new() }
        else { format!("{:x}", Sha256::digest(&archive)) };
    let command = format!("python3 -c 'import base64,sys;exec(base64.b64decode(sys.stdin.buffer.readline()))' {action} {digest}");
    let mut channel = handle.channel_open_session().await.map_err(|_| "ssh.unavailable".to_string())?;
    channel.exec(true, command).await.map_err(|_| "ssh.unavailable".to_string())?;
    let mut bootstrap = base64::engine::general_purpose::STANDARD.encode(SCRIPT).into_bytes();
    bootstrap.push(b'\n');
    channel.data_bytes(bootstrap).await.map_err(|_| "ssh.transfer".to_string())?;
    if !archive.is_empty() {
        channel.data_bytes(archive).await.map_err(|_| "ssh.transfer".to_string())?;
    }
    if let Some(data) = payload {
        channel.data_bytes(data).await.map_err(|_| "ssh.transfer".to_string())?;
    }
    channel.eof().await.map_err(|_| "ssh.transfer".to_string())?;
    let mut output = Vec::new();
    let mut stderr = Vec::new();
    let mut exit = None;
    let wait = async {
        while let Some(message) = channel.wait().await {
            match message {
                ChannelMsg::Data { data } => {
                    if output.len() + data.len() > (if action == "moments" { 2_100_000 } else { 65536 }) {
                        return Err("ssh.response".to_string());
                    }
                    output.extend_from_slice(&data);
                }
                ChannelMsg::ExtendedData { data, ext: 1 } => {
                    if stderr.len() + data.len() > 4096 {
                        return Err("ssh.remoteError".to_string());
                    }
                    stderr.extend_from_slice(&data);
                }
                ChannelMsg::ExitStatus { exit_status } => exit = Some(exit_status),
                _ => {}
            }
        }
        Ok(())
    };
    tokio::time::timeout(Duration::from_secs(75), wait).await
        .map_err(|_| "ssh.timeout".to_string())??;
    let _ = handle.disconnect(Disconnect::ByApplication, "", "English").await;
    let text = String::from_utf8(output).map_err(|_| "ssh.response".to_string())?;
    let result: serde_json::Value = text.lines().rev()
        .find(|line| !line.trim().is_empty())
        .and_then(|line| serde_json::from_str(line.trim()).ok())
        .ok_or_else(|| {
            let error = String::from_utf8_lossy(&stderr);
            if error.contains("python3: not found") || error.contains("python3: command not found") {
                "ssh.pythonMissing".to_string()
            } else if stderr.is_empty() {
                "ssh.response".to_string()
            } else {
                "ssh.remoteError".to_string()
            }
        })?;
    if exit != Some(0) || result["ok"].as_bool() != Some(true) {
        if action.starts_with("music_") || action.starts_with("calibration_") {
            if let Some(message) = result["message"].as_str() {
                return Err(message.chars().take(200).collect());
            }
        }
        return Err(format!("ssh.{}", result["code"].as_str().unwrap_or("installFailed")));
    }
    Ok(result)
}
