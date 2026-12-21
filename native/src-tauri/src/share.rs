use serde_json::{json, Value};
use std::fs::{self, OpenOptions};
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use tauri::ipc::{InvokeBody, Request};
use tauri::{AppHandle, Manager, State};
use tauri_plugin_opener::OpenerExt;

const DISCUSSIONS: &str = "https://github.com/DominikaJakubczyk/snapphonic/discussions";
const LIMIT: usize = 64 * 1024 * 1024;
const KINDS: [&str; 3] = [".snapphonic.json", ".wav", ".mid"];
const RESERVED: [&str; 22] = [
    "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8",
    "COM9", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
];

/// Files this window saved, the only ones it may show in a file manager.
#[derive(Default)]
pub struct SavedExports(Mutex<Vec<PathBuf>>);

fn decode(value: &str) -> Option<String> {
    let bytes = value.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            out.push(u8::from_str_radix(value.get(i + 1..i + 3)?, 16).ok()?);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8(out).ok()
}

/// A safe file name stem and its kind, never a path.
fn file_name(raw: &str) -> Option<(String, &'static str)> {
    let kind = KINDS.iter().copied().find(|kind| raw.to_ascii_lowercase().ends_with(kind))?;
    let stem: String = raw[..raw.len() - kind.len()]
        .chars()
        .map(|c| if c.is_control() || "<>:\"/\\|?*".contains(c) { '-' } else { c })
        .collect();
    let stem: String = stem
        .trim()
        .trim_start_matches('.')
        .chars()
        .take(80)
        .collect();
    let mut stem = stem.trim_end_matches(|c| c == '.' || c == ' ').trim().to_string();
    if stem.is_empty() {
        stem = "snapphonic".into();
    }
    if RESERVED.contains(&stem.split('.').next().unwrap_or("").trim().to_ascii_uppercase().as_str()) {
        stem.insert(0, '_');
    }
    Some((stem, kind))
}

/// Only download folders: the system one, on Android also the app's own.
fn folders(app: &AppHandle) -> Vec<PathBuf> {
    let path = app.path();
    let mut list = Vec::new();
    #[cfg(target_os = "android")]
    list.push(PathBuf::from("/storage/emulated/0/Download"));
    if let Ok(dir) = path.download_dir() {
        list.push(dir);
    }
    #[cfg(desktop)]
    if list.is_empty() {
        if let Ok(home) = path.home_dir() {
            list.push(home.join("Downloads"));
        }
    }
    list.dedup();
    list
}

/// Writes a new file next to the others and never replaces one that exists.
fn write_new(dir: &Path, stem: &str, kind: &str, data: &[u8]) -> std::io::Result<PathBuf> {
    fs::create_dir_all(dir)?;
    for number in 1..1000 {
        let name = if number == 1 { format!("{stem}{kind}") } else { format!("{stem} ({number}){kind}") };
        let path = dir.join(name);
        match OpenOptions::new().write(true).create_new(true).open(&path) {
            Ok(mut file) => {
                if let Err(error) = file.write_all(data).and_then(|_| file.sync_all()) {
                    drop(file);
                    let _ = fs::remove_file(&path);
                    return Err(error);
                }
                return Ok(path);
            }
            Err(error) if error.kind() == ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error),
        }
    }
    Err(std::io::Error::new(ErrorKind::AlreadyExists, "no free file name"))
}

fn body(request: &Request<'_>) -> Option<Vec<u8>> {
    match request.body() {
        InvokeBody::Raw(bytes) => Some(bytes.clone()),
        InvokeBody::Json(Value::Array(items)) => items
            .iter()
            .map(|item| item.as_u64().and_then(|value| u8::try_from(value).ok()))
            .collect(),
        _ => None,
    }
}

#[tauri::command]
pub fn save_export(app: AppHandle, saved: State<'_, SavedExports>, request: Request<'_>) -> Result<Value, String> {
    let data = body(&request).filter(|data| !data.is_empty() && data.len() <= LIMIT).ok_or("share.failed")?;
    let raw = request
        .headers()
        .get("x-file-name")
        .and_then(|value| value.to_str().ok())
        .and_then(decode)
        .ok_or("share.failed")?;
    let (stem, kind) = file_name(&raw).ok_or("share.failed")?;
    for dir in folders(&app) {
        if let Ok(path) = write_new(&dir, &stem, kind, &data) {
            saved.0.lock().map_err(|_| "share.failed")?.push(path.clone());
            let label = |path: &Path| path.file_name().map(|name| name.to_string_lossy().into_owned());
            return Ok(json!({
                "path": path.to_string_lossy(),
                "name": label(&path),
                "folder": label(&dir).unwrap_or_else(|| dir.to_string_lossy().into_owned()),
                "reveal": cfg!(desktop),
            }));
        }
    }
    Err("share.failed".into())
}

#[tauri::command]
pub fn reveal_export(app: AppHandle, saved: State<'_, SavedExports>, path: String) -> Result<(), String> {
    let path = PathBuf::from(path);
    if !saved.0.lock().map_err(|_| "share.failed")?.contains(&path) {
        return Err("share.failed".into());
    }
    app.opener().reveal_item_in_dir(&path).map_err(|e| e.to_string())
}

#[tauri::command]
pub fn open_discussions(app: AppHandle) -> Result<(), String> {
    app.opener().open_url(DISCUSSIONS, None::<&str>).map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_stay_inside_the_folder() {
        assert_eq!(file_name("Cwał Walkirii.wav"), Some(("Cwał Walkirii".into(), ".wav")));
        assert_eq!(file_name("../../etc/passwd.snapphonic.json"), Some(("-..-etc-passwd".into(), ".snapphonic.json")));
        assert_eq!(file_name("..\\x.MID"), Some(("-x".into(), ".mid")));
        assert_eq!(file_name(".wav"), Some(("snapphonic".into(), ".wav")));
        assert_eq!(file_name("con.wav"), Some(("_con".into(), ".wav")));
        assert_eq!(file_name("song.exe"), None);
        assert_eq!(file_name("song.json"), None);
        assert_eq!(file_name("a\u{0}b.wav"), Some(("a-b".into(), ".wav")));
        assert_eq!(file_name(&format!("{}.wav", "ż".repeat(200))).unwrap().0.chars().count(), 80);
    }

    #[test]
    fn names_decode() {
        assert_eq!(decode("Cwa%C5%82%20Walkirii.wav").as_deref(), Some("Cwał Walkirii.wav"));
        assert_eq!(decode("bad%2"), None);
        assert_eq!(decode("bad%ZZ"), None);
        assert_eq!(decode("%FF"), None);
    }

    #[test]
    fn files_are_never_replaced() {
        let dir = std::env::temp_dir().join(format!("snapphonic-share-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        let first = write_new(&dir, "Song", ".wav", b"one").unwrap();
        let second = write_new(&dir, "Song", ".wav", b"two").unwrap();
        assert_eq!(first.file_name().unwrap(), "Song.wav");
        assert_eq!(second.file_name().unwrap(), "Song (2).wav");
        assert_eq!(fs::read(&first).unwrap(), b"one");
        assert_eq!(fs::read(&second).unwrap(), b"two");
        fs::remove_dir_all(&dir).unwrap();
    }
}
