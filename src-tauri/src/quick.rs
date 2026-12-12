use serde_json::{json, Value};
use std::{fs, path::PathBuf, sync::Mutex};
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};

const DEFAULT: &str = "Ctrl+Shift+Space";
pub struct Binding {
    path: PathBuf,
    value: String,
    registered: bool,
}
impl Binding {
    fn status(&self) -> Value {
        json!({"value":self.value,"registered":self.registered})
    }
}

fn allowed(value: &str) -> bool {
    if value.is_empty() {
        return true;
    }
    let Some((mods, key)) = value.rsplit_once('+') else {
        return false;
    };
    matches!(mods, "Ctrl+Shift" | "Ctrl+Alt" | "Alt+Shift")
        && (key == "Space" || (key.len() == 1 && key.as_bytes()[0].is_ascii_uppercase()))
}

pub type BindingState = Mutex<Option<Binding>>;

fn init_binding(app: &AppHandle) -> tauri::Result<Binding> {
    let path = app.path().app_local_data_dir()?.join("shortcut.txt");
    #[cfg(debug_assertions)]
    let path = std::env::var_os("MEMORA_TEST_DB")
        .map(|db| PathBuf::from(db).with_extension("shortcut.txt"))
        .unwrap_or(path);
    let value = fs::read_to_string(&path)
        .ok()
        .filter(|s| allowed(s))
        .unwrap_or_else(|| DEFAULT.to_owned());
    let registered = !value.is_empty() && app.global_shortcut().register(value.as_str()).is_ok();
    Ok(Binding {
        path,
        value,
        registered,
    })
}

pub fn setup(app: &tauri::App) -> tauri::Result<()> {
    let state = app.state::<BindingState>();
    let mut slot = state
        .lock()
        .map_err(|_| std::io::Error::other("shortcut_state"))?;
    if slot.is_none() {
        *slot = Some(init_binding(app.handle())?);
    }
    Ok(())
}

pub fn plugin() -> tauri::plugin::TauriPlugin<tauri::Wry> {
    tauri_plugin_global_shortcut::Builder::new()
        .with_handler(|app, _, event| {
            if event.state() == ShortcutState::Pressed {
                let _ = toggle(app);
            }
        })
        .build()
}

#[tauri::command]
pub fn shortcut(app: AppHandle, value: Option<String>) -> Result<Value, String> {
    let state = app.state::<BindingState>();
    let mut slot = state.lock().map_err(|_| "settings")?;
    if slot.is_none() {
        *slot = Some(init_binding(&app).map_err(|_| "settings")?);
    }
    let binding = slot.as_mut().unwrap();
    let Some(next) = value else {
        return Ok(binding.status());
    };
    if !allowed(&next) {
        return Err("invalid".into());
    }
    if binding.registered && binding.value == next {
        return Ok(binding.status());
    }
    let hotkeys = app.global_shortcut();
    if !next.is_empty() {
        hotkeys.register(next.as_str()).map_err(|_| "occupied")?;
    }
    let tmp = binding.path.with_extension("tmp");
    let save = || -> std::io::Result<()> {
        fs::create_dir_all(binding.path.parent().unwrap())?;
        fs::write(&tmp, &next)?;
        fs::rename(&tmp, &binding.path)
    };
    if save().is_err() {
        if !next.is_empty() {
            let _ = hotkeys.unregister(next.as_str());
        }
        return Err("settings".into());
    }
    if binding.registered && hotkeys.unregister(binding.value.as_str()).is_err() {
        if !next.is_empty() {
            let _ = hotkeys.unregister(next.as_str());
        }
        let _ = fs::write(&binding.path, &binding.value);
        return Err("settings".into());
    }
    binding.registered = !next.is_empty();
    binding.value = next;
    Ok(binding.status())
}

fn hide(window: &tauri::WebviewWindow) -> tauri::Result<()> {
    window.emit_to("quick", "quick-hidden", ())?;
    window.hide()
}

fn toggle(app: &AppHandle) -> tauri::Result<()> {
    if let Some(window) = app.get_webview_window("quick") {
        if window.is_visible()? && window.is_focused()? {
            hide(&window)?;
        } else {
            window.unminimize()?;
            window.show()?;
            window.set_focus()?;
            window.emit_to("quick", "quick-focus", ())?;
        }
    }
    Ok(())
}

#[tauri::command]
pub fn quick_window(
    app: AppHandle,
    action: String,
    selection: Option<Value>,
) -> Result<(), String> {
    let quick = app.get_webview_window("quick").ok_or("window")?;
    let main = app.get_webview_window("main").ok_or("window")?;
    let result = match action.as_str() {
        "toggle" => toggle(&app),
        "hide" => hide(&quick),
        "drag" => quick.start_dragging(),
        "main" => main
            .unminimize()
            .and_then(|_| main.show())
            .and_then(|_| main.set_focus())
            .and_then(|_| {
                if let Some(data) = selection {
                    main.emit_to("main", "quick-selection", data)
                } else {
                    Ok(())
                }
            })
            .and_then(|_| hide(&quick)),
        _ => return Err("invalid".into()),
    };
    result.map_err(|_| "window".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn supported_keys() {
        for value in [DEFAULT, "Ctrl+Alt+M", "Alt+Shift+Z", ""] {
            assert!(allowed(value));
            if !value.is_empty() {
                assert!(value
                    .parse::<tauri_plugin_global_shortcut::Shortcut>()
                    .is_ok());
            }
        }
        for value in ["Q", "Ctrl+K", "Alt+F4", "Ctrl+Shift+", "Ctrl+Alt+M+N"] {
            assert!(!allowed(value));
        }
    }
}
