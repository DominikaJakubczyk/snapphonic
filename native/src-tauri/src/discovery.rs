use mdns_sd::{ServiceDaemon, ServiceEvent};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::io::Read;
use std::sync::Mutex;
use std::net::{Ipv4Addr, SocketAddr, SocketAddrV4, TcpStream};
use std::time::{Duration, Instant};

const SERVICE: &str = "_snapmaker._tcp.local.";
const API_PORT: u16 = 7125;
static HOMING_LOCK: Mutex<()> = Mutex::new(());

#[derive(Clone, Serialize, Deserialize)]
pub struct Printer {
    pub ip: String,
    pub name: String,
    pub serial: Option<String>,
    pub source: String,
}

fn http_client() -> Result<reqwest::blocking::Client, String> {
    reqwest::blocking::Client::builder()
        .timeout(Duration::from_millis(1500))
        .redirect(reqwest::redirect::Policy::none())
        .no_proxy()
        .build()
        .map_err(|e| e.to_string())
}

fn read_json_port(client: &reqwest::blocking::Client, ip: Ipv4Addr, port: u16, endpoint: &str) -> Result<Value, String> {
    let response = client.get(format!("http://{ip}:{port}{endpoint}"))
        .send().map_err(|_| "native.001".to_string())?;
    if !response.status().is_success() {
        return Err(format!("HTTP {}", response.status().as_u16()));
    }
    let mut payload = Vec::new();
    response.take(1024 * 1024 + 1).read_to_end(&mut payload)
        .map_err(|_| "native.002".to_string())?;
    if payload.len() > 1024 * 1024 {
        return Err("native.003".into());
    }
    serde_json::from_slice(&payload).map_err(|_| "native.004".into())
}

fn read_json(client: &reqwest::blocking::Client, ip: Ipv4Addr, endpoint: &str) -> Result<Value, String> {
    read_json_port(client, ip, API_PORT, endpoint)
}

fn allowed_address(ip: Ipv4Addr) -> bool {
    ip.is_private() && !ip.is_broadcast() && !ip.is_unspecified()
}

pub fn verify(ip: &str) -> Result<Printer, String> {
    let ipv4: Ipv4Addr = ip.parse().map_err(|_| "native.005".to_string())?;
    if !allowed_address(ipv4) {
        return Err("native.006".into());
    }
    let client = http_client()?;
    let server = read_json(&client, ipv4, "/server/info")?;
    let parts = server["result"]["components"].as_array().ok_or("native.004")?;
    if !parts.iter().any(|component| component.as_str() == Some("snapmakercloud")) {
        return Err("native.007".into());
    }
    let system = read_json(&client, ipv4, "/machine/system_info")?;
    let identity = &system["result"]["system_info"]["product_info"];
    let (name, serial) = if identity["machine_type"].as_str() == Some("Snapmaker U1") {
        (identity["device_name"].as_str().filter(|name| !name.trim().is_empty())
            .unwrap_or("Snapmaker U1").to_owned(),
         identity["serial_number"].as_str().filter(|sn| !sn.is_empty()).map(str::to_owned))
    } else {
        let config = read_json(&client, ipv4, "/printer/objects/query?configfile")?;
        let printer = &config["result"]["status"]["configfile"]["config"]["printer"];
        if printer["kinematics"].as_str() != Some("corexy")
            || printer["max_physical_extruder_num"].as_str() != Some("4") {
            return Err("native.008".into());
        }
        ("Snapmaker U1".to_owned(), None)
    };
    Ok(Printer { ip: ip.into(), name, serial, source: "ip".into() })
}

pub fn scan() -> Result<Vec<Printer>, String> {
    let daemon = match ServiceDaemon::new() {
        Ok(daemon) => daemon,
        Err(_) => return Ok(subnet_fallback()),
    };
    let receiver = match daemon.browse(SERVICE) {
        Ok(receiver) => receiver,
        Err(_) => {
            let _ = daemon.shutdown();
            return Ok(subnet_fallback());
        }
    };
    let deadline = Instant::now() + Duration::from_secs(3);
    let mut discovered = BTreeMap::new();
    while let Some(remaining) = deadline.checked_duration_since(Instant::now()) {
        match receiver.recv_timeout(remaining.min(Duration::from_millis(250))) {
            Ok(ServiceEvent::ServiceResolved(service)) if service.get_port() == 1884 => {
                let serial = service.get_property_val_str("sn").filter(|s| !s.is_empty()).map(str::to_owned);
                let label = service.get_property_val_str("device_name").filter(|s| !s.is_empty()).unwrap_or("Snapmaker U1");
                for ip in service.get_addresses_v4() {
                    if allowed_address(ip) {
                        discovered.entry(ip).or_insert_with(|| (label.to_string(), serial.clone()));
                    }
                }
            }
            Ok(_) => {}
            Err(_) => continue,
        }
    }
    let _ = daemon.stop_browse(SERVICE);
    let _ = daemon.shutdown();
    let mut printers = Vec::new();
    for (ip, (name, serial)) in discovered {
        if let Ok(mut printer) = verify(&ip.to_string()) {
            if serial.as_deref().is_some_and(|sn| printer.serial.as_deref() != Some(sn)) {
                continue;
            }
            if printer.name == "Snapmaker U1" && !name.is_empty() {
                printer.name = name;
            }
            printer.source = "mdns".into();
            printers.push(printer);
        }
    }
    if printers.is_empty() {
        printers.extend(subnet_fallback());
    }
    Ok(printers)
}

fn subnet_fallback() -> Vec<Printer> {
    let mut candidates = Vec::new();
    let mut prefix = None;
    if let Ok(interfaces) = if_addrs::get_if_addrs() {
        for iface in interfaces {
            let label = iface.name.to_lowercase();
            if ["tun", "docker", "veth", "virbr", "wg", "tailscale", "vmnet"]
                .iter().any(|name| label.contains(name)) {
                continue;
            }
            if let if_addrs::IfAddr::V4(address) = iface.addr {
                if !allowed_address(address.ip) || address.netmask != Ipv4Addr::new(255, 255, 255, 0) {
                    continue;
                }
                let octets = address.ip.octets();
                prefix = Some((octets[0], octets[1], octets[2], octets[3]));
                break;
            }
        }
    }
    let Some((a, b, c, own)) = prefix else { return candidates; };
    for block in (1..=254_u8).filter(|last| *last != own).collect::<Vec<_>>().chunks(16) {
        let results: Vec<bool> = std::thread::scope(|scope| {
            block.iter().map(|last| {
                let ip = Ipv4Addr::new(a, b, c, *last);
                scope.spawn(move || {
                    TcpStream::connect_timeout(&SocketAddr::V4(SocketAddrV4::new(ip, API_PORT)),
                        Duration::from_millis(140)).is_ok()
                })
            }).map(|thread| thread.join().unwrap_or(false)).collect()
        });
        for (last, open) in block.iter().zip(results) {
            if open {
                if let Ok(mut printer) = verify(&Ipv4Addr::new(a, b, c, *last).to_string()) {
                    printer.source = "lan".into();
                    candidates.push(printer);
                }
            }
        }
    }
    candidates
}

pub fn status(ip: &str, expected_serial: Option<&str>) -> Result<Value, String> {
    let ipv4: Ipv4Addr = ip.parse().map_err(|_| "native.009".to_string())?;
    if !allowed_address(ipv4) {
        return Err("native.010".into());
    }
    if let Some(serial) = expected_serial {
        let identity = read_json(&http_client()?, ipv4, "/machine/system_info")?;
        if identity["result"]["system_info"]["product_info"]["serial_number"].as_str() != Some(serial) {
            return Err("native.011".into());
        }
    }
    let data = read_json(&http_client()?, ipv4,
        "/printer/objects/query?webhooks&print_stats&toolhead&idle_timeout&motion_report&stepper_enable&virtual_sdcard&pause_resume&heater_bed&extruder&extruder1&extruder2&extruder3")?;
    let s = &data["result"]["status"];
    if s["webhooks"].is_null() || s["print_stats"].is_null() {
        return Err("native.012".into());
    }
    let homed = s["toolhead"]["homed_axes"].as_str().unwrap_or("") == "xyz";
    let ready = s["webhooks"]["state"].as_str() == Some("ready");
    let heaters = ["heater_bed", "extruder", "extruder1", "extruder2", "extruder3"];
    let targets_off = heaters.iter().all(|key| s[key]["target"].as_f64() == Some(0.0));
    let cooled = heaters.iter().all(|key| s[key]["temperature"].as_f64()
        .is_some_and(|value| value.is_finite() && value <= 40.0));
    let steppers_on = ["stepper_x", "stepper_y", "stepper_z"].iter()
        .all(|axis| s["stepper_enable"]["steppers"][axis].as_bool() == Some(true));
    let motion_idle = matches!(s["print_stats"]["state"].as_str(), Some("standby" | "complete"))
        && s["virtual_sdcard"]["is_active"].as_bool() == Some(false)
        && s["pause_resume"]["is_paused"].as_bool() == Some(false)
        && ["Ready", "Idle"].contains(&s["idle_timeout"]["state"].as_str().unwrap_or(""))
        && s["motion_report"]["live_velocity"].as_f64().is_some_and(|v| v.abs() < 0.001);
    let idle = motion_idle && targets_off && cooled && steppers_on;
    Ok(serde_json::json!({
        "connected": true,
        "klipper_state": s["webhooks"]["state"],
        "print_state": s["print_stats"]["state"],
        "homed_axes": s["toolhead"]["homed_axes"],
        "motion_idle": motion_idle && targets_off,
        "idle_state": s["idle_timeout"]["state"],
        "homing": HOMING_LOCK.try_lock().is_err() && !idle,
        "safe_to_play": ready && homed && idle,
        "motion_adapter": false,
        "reason_code": if !ready { "printer.unavailable" }
                  else if !homed { "printer.unhomed" }
                  else if !motion_idle { "printer.busy" }
                  else if !steppers_on { "printer.motorsOff" }
                  else if !targets_off { "printer.heating" }
                  else if !cooled { "printer.cooling" }
                  else { "printer.moduleMissing" }
    }))
}


pub fn home(ip: &str, expected_serial: Option<&str>) -> Result<Value, String> {
    let _lock = HOMING_LOCK.try_lock().map_err(|_| "homing.busy".to_string())?;
    let state = status(ip, expected_serial)?;
    if state["klipper_state"] != "ready" || !matches!(state["print_state"].as_str(), Some("standby" | "complete"))
        || state["motion_idle"] != true {
        return Err("homing.busy".into());
    }
    let ipv4: Ipv4Addr = ip.parse().map_err(|_| "native.009".to_string())?;
    let client = http_client()?;
    let data = read_json(&client, ipv4,
        "/printer/objects/query?idle_timeout&motion_report&heater_bed&extruder&extruder1&extruder2&extruder3")?;
    let s = &data["result"]["status"];
    if !["Ready", "Idle"].contains(&s["idle_timeout"]["state"].as_str().unwrap_or(""))
        || s["motion_report"]["live_velocity"].as_f64().is_none_or(|v| v.abs() > 0.001)
        || ["heater_bed", "extruder", "extruder1", "extruder2", "extruder3"]
            .iter().any(|key| s[key]["target"].as_f64() != Some(0.0)) {
        return Err("homing.busy".into());
    }
    let response = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(180))
        .redirect(reqwest::redirect::Policy::none())
        .no_proxy().build().map_err(|_| "homing.failed".to_string())?
        .post(format!("http://{ipv4}:{API_PORT}/printer/gcode/script"))
        .json(&serde_json::json!({"script":"G28\nM400"}))
        .send().map_err(|_| "homing.failed".to_string())?;
    if !response.status().is_success() {
        return Err("homing.failed".into());
    }
    let result: Value = response.json().map_err(|_| "homing.failed".to_string())?;
    if !result["error"].is_null() || result["result"].is_null() {
        return Err("homing.failed".into());
    }
    let after = status(ip, expected_serial)?;
    if after["homed_axes"] != "xyz" || after["klipper_state"] != "ready" {
        return Err("homing.unconfirmed".into());
    }
    Ok(after)
}


pub fn emergency_stop(ip: &str, expected_serial: Option<&str>) -> Result<(), String> {
    let printer = verify(ip)?;
    if expected_serial.is_some_and(|serial| printer.serial.as_deref() != Some(serial)) {
        return Err("native.011".into());
    }
    let ipv4: Ipv4Addr = ip.parse().map_err(|_| "native.009".to_string())?;
    let response = http_client()?.post(format!("http://{ipv4}:{API_PORT}/printer/emergency_stop"))
        .timeout(Duration::from_secs(8)).send().map_err(|_| "music.emergencyFailed".to_string())?;
    if response.status().is_success() {
        Ok(())
    } else {
        Err("music.emergencyFailed".into())
    }
}
