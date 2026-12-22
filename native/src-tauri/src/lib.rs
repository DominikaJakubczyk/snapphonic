mod discovery;
mod ssh_install;
mod release_feed;
mod share;

use discovery::Printer;
use std::fs;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;
use std::path::PathBuf;
use tauri::Manager;

#[derive(Default)]
struct CalibrationHeartbeat {
    generation: AtomicU64,
}

fn selection_path(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    Ok(app.path().app_config_dir().map_err(|e| e.to_string())?.join("printer.json"))
}

#[tauri::command]
async fn discover_printers() -> Result<Vec<Printer>, String> {
    tauri::async_runtime::spawn_blocking(discovery::scan)
        .await.map_err(|e| e.to_string())?
}

#[tauri::command]
async fn connect_printer(app: tauri::AppHandle, ip: String, serial: Option<String>) -> Result<Printer, String> {
    let address = ip.clone();
    let printer = tauri::async_runtime::spawn_blocking(move || discovery::verify(&address))
        .await.map_err(|e| e.to_string())??;
    if serial.as_deref().is_some_and(|expected| printer.serial.as_deref() != Some(expected)) {
        return Err("native.013".into());
    }
    let path = selection_path(&app)?;
    fs::create_dir_all(path.parent().ok_or("Brak katalogu konfiguracji")?)
        .map_err(|e| e.to_string())?;
    let content = serde_json::to_vec(&printer).map_err(|e| e.to_string())?;
    let temp = path.with_extension("tmp");
    fs::write(&temp, content).map_err(|e| e.to_string())?;
    fs::rename(temp, path).map_err(|e| e.to_string())?;
    Ok(printer)
}

#[tauri::command]
fn saved_printer(app: tauri::AppHandle) -> Option<Printer> {
    fs::read(selection_path(&app).ok()?).ok()
        .and_then(|data| serde_json::from_slice(&data).ok())
}

#[tauri::command]
fn forget_printer(app: tauri::AppHandle) -> Result<(), String> {
    let path = selection_path(&app)?;
    if path.exists() {
        fs::remove_file(path).map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[tauri::command]
async fn printer_status(ip: String, serial: Option<String>) -> Result<serde_json::Value, String> {
    tauri::async_runtime::spawn_blocking(move || discovery::status(&ip, serial.as_deref()))
        .await.map_err(|e| e.to_string())?
}

#[tauri::command]
async fn home_printer(ip: String, serial: Option<String>) -> Result<serde_json::Value, String> {
    tauri::async_runtime::spawn_blocking(move || discovery::home(&ip, serial.as_deref()))
        .await.map_err(|_| "homing.failed".to_string())?
}

#[tauri::command]
async fn calibration_status(app: tauri::AppHandle, ip: String, serial: Option<String>) -> Result<serde_json::Value, String> {
    let result = ssh_install::manage(app, ip, serial,
        ssh_install::SshCredentials::factory(), "calibration".into(), false).await?;
    Ok(result.get("calibration").cloned().unwrap_or_else(||
        serde_json::json!({"available": false, "state": "unavailable"})))
}

#[tauri::command]
async fn ssh_host_key(app: tauri::AppHandle, ip: String, serial: Option<String>) -> Result<ssh_install::HostKeyStatus, String> {
    let result = ssh_install::host_key(app, ip, serial).await;
    if let Err(ref reason) = result { eprintln!("Snapphonic SSH host verification: {reason}"); }
    result
}

#[tauri::command]
async fn ssh_trust_host(app: tauri::AppHandle, ip: String, serial: Option<String>, fingerprint: String) -> Result<(), String> {
    ssh_install::trust_host(app, ip, serial, fingerprint).await
}

#[tauri::command]
async fn ssh_forget_host(app: tauri::AppHandle, ip: String, serial: Option<String>) -> Result<(), String> {
    ssh_install::forget_host(app, ip, serial).await
}

#[tauri::command]
async fn ssh_manage(app: tauri::AppHandle, ip: String, serial: Option<String>, credentials: ssh_install::SshCredentials, action: String, persistent: Option<bool>) -> Result<serde_json::Value, String> {
    let result = ssh_install::manage(app, ip, serial, credentials, action.clone(), persistent == Some(true)).await;
    if let Err(ref reason) = result { eprintln!("Snapphonic SSH {action} failed: {reason}"); }
    result
}

#[tauri::command]
async fn calibration_control(app: tauri::AppHandle, ip: String, serial: Option<String>, action: String, bed_clear: bool) -> Result<serde_json::Value, String> {
    if matches!(action.as_str(), "calibration_start" | "calibration_resume") {
        let address = ip.clone();
        let expected = serial.clone();
        let state = tauri::async_runtime::spawn_blocking(move || discovery::status(&address, expected.as_deref()))
            .await.map_err(|_| "music.notReady".to_string())??;
        if state["safe_to_play"].as_bool() != Some(true) {
            return Err("music.notReady".into());
        }
    }
    let result = ssh_install::calibration(app.clone(), ip.clone(), serial.clone(), action.clone(), bed_clear).await?;
    if action == "calibration_stop" {
        app.state::<CalibrationHeartbeat>().generation.fetch_add(1, Ordering::SeqCst);
    } else if matches!(action.as_str(), "calibration_start" | "calibration_resume")
        && result["calibration"]["state"].as_str() == Some("running") {
        let token = app.state::<CalibrationHeartbeat>().generation.fetch_add(1, Ordering::SeqCst) + 1;
        tauri::async_runtime::spawn(async move {
            let mut failed = 0;
            loop {
                tokio::time::sleep(Duration::from_secs(12)).await;
                if app.state::<CalibrationHeartbeat>().generation.load(Ordering::SeqCst) != token {
                    break;
                }
                let selected = saved_printer(app.clone());
                if !selected.is_some_and(|printer| printer.ip == ip && printer.serial == serial) {
                    break;
                }
                match ssh_install::calibration(app.clone(), ip.clone(), serial.clone(), "calibration_ping".into(), false).await {
                    Ok(status) if status["calibration"]["state"].as_str() == Some("running") => failed = 0,
                    Err(_) => {
                        failed += 1;
                        if failed >= 3 { break; }
                    }
                    _ => break,
                }
            }
        });
    }
    Ok(result)
}

#[tauri::command]
async fn emergency_stop(ip: String, serial: Option<String>) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || discovery::emergency_stop(&ip, serial.as_deref()))
        .await.map_err(|_| "music.emergencyFailed".to_string())?
}

#[tauri::command]
async fn printer_moments(app: tauri::AppHandle, ip: String, serial: Option<String>, settings: Option<serde_json::Value>) -> Result<serde_json::Value, String> {
    ssh_install::moments(app, ip, serial, settings).await
}

#[tauri::command]
async fn play_song(app: tauri::AppHandle, ip: String, serial: Option<String>, song: serde_json::Value, bed_clear: bool) -> Result<serde_json::Value, String> {
    let address = ip.clone();
    let expected = serial.clone();
    let state = tauri::async_runtime::spawn_blocking(move || discovery::status(&address, expected.as_deref()))
        .await.map_err(|_| "music.notReady".to_string())??;
    if state["safe_to_play"].as_bool() != Some(true) {
        return Err("music.notReady".into());
    }
    ssh_install::play(app, ip, serial, song, bed_clear).await
}

#[tauri::command]
fn system_locale() -> Option<String> {
    sys_locale::get_locale()
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .manage(CalibrationHeartbeat::default())
        .manage(share::SavedExports::default())
        .plugin(tauri_plugin_opener::init())
        .invoke_handler(tauri::generate_handler![
            discover_printers, connect_printer, saved_printer, forget_printer,
            printer_status, home_printer, calibration_status, ssh_host_key, ssh_trust_host,
            ssh_forget_host, ssh_manage, printer_moments, play_song, calibration_control, emergency_stop, system_locale,
            release_feed::check_release, release_feed::open_releases,
            share::save_export, share::reveal_export, share::open_discussions
        ])
        .run(tauri::generate_context!())
        .expect("Snapphonic native window failed");
}
