use serde_json::{json, Value};
use std::time::Duration;
use tauri::AppHandle;
use tauri_plugin_opener::OpenerExt;

const RELEASES: &str = "https://github.com/DominikaJakubczyk/snapphonic/releases/latest";
const API: &str = "https://api.github.com/repos/DominikaJakubczyk/snapphonic/releases/latest";

fn version(value: &str) -> Option<[u64; 3]> {
    let mut numbers = [0; 3];
    let mut parts = value.trim_start_matches('v').split('.');
    for number in &mut numbers {
        let part = parts.next()?;
        if part.is_empty() || (part.len() > 1 && part.starts_with('0')) {
            return None;
        }
        *number = part.parse().ok()?;
    }
    if parts.next().is_some() || numbers[0] != 1 {
        return None;
    }
    Some(numbers)
}

#[tauri::command]
pub async fn check_release(app: AppHandle) -> Result<Value, String> {
    let current = app.package_info().version.to_string();
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(7))
        .user_agent("Snapphonic")
        .build().map_err(|e| e.to_string())?;
    let response = client.get(API).send().await
        .map_err(|e| e.to_string())?
        .error_for_status().map_err(|e| e.to_string())?;
    if response.content_length().is_some_and(|length| length > 65_536) {
        return Err("Release response too large".into());
    }
    let bytes = response.bytes().await.map_err(|e| e.to_string())?;
    if bytes.len() > 65_536 {
        return Err("Release response too large".into());
    }
    let release: Value = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
    let latest = release.get("tag_name").and_then(Value::as_str)
        .ok_or("Missing release tag")?.trim_start_matches('v');
    let available = version(latest).ok_or("Invalid release version")?
        > version(&current).ok_or("Invalid app version")?;
    Ok(json!({ "current": current, "latest": latest, "available": available }))
}

#[tauri::command]
pub fn open_releases(app: AppHandle) -> Result<(), String> {
    app.opener().open_url(RELEASES, None::<&str>).map_err(|e| e.to_string())
}
