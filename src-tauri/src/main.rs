#![windows_subsystem = "windows"]
mod quick;
use serde_json::{json, Value};
use std::{
    io::{BufRead, BufReader, Write},
    os::windows::process::CommandExt,
    path::PathBuf,
    process::{Child, ChildStdout, Command, Stdio},
    sync::Mutex,
};
use tauri::{DragDropEvent, Emitter, Manager, WindowEvent};

// Only paths supplied by the OS can enter the queue. The renderer gets one-use IDs.
#[derive(Default)]
struct Pending {
    next: u64,
    paths: std::collections::HashMap<u64, PathBuf>,
}
impl Pending {
    fn register(&mut self, paths: Vec<PathBuf>) -> Vec<Value> {
        paths.into_iter().map(|path| {
            self.next += 1;
            let entry = json!({"token":self.next,"name":path.file_name().unwrap_or_default().to_string_lossy()});
            self.paths.insert(self.next, path);
            entry
        }).collect()
    }
}
fn register(app: &tauri::AppHandle, paths: Vec<PathBuf>) -> Result<Vec<Value>, String> {
    Ok(app
        .state::<Mutex<Pending>>()
        .lock()
        .map_err(|_| "engine")?
        .register(paths))
}

struct Engine {
    child: Child,
    output: BufReader<ChildStdout>,
    seq: u64,
}
impl Engine {
    fn start(path: PathBuf) -> std::io::Result<Self> {
        let mut command = Command::new(path);
        #[cfg(debug_assertions)]
        if let Some(db) = std::env::var_os("MEMORA_TEST_DB") {
            command.arg("--db").arg(db);
        }
        let mut child = command
            .creation_flags(0x08000000)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()?;
        let output = BufReader::new(child.stdout.take().unwrap());
        Ok(Self {
            child,
            output,
            seq: 0,
        })
    }
    fn request(&mut self, op: &str, args: Value) -> std::io::Result<Value> {
        self.seq += 1;
        writeln!(
            self.child.stdin.as_mut().unwrap(),
            "{}",
            json!({"v":1,"id":self.seq,"op":op,"args":args})
        )?;
        let mut s = String::new();
        self.output.read_line(&mut s)?;
        let data: Value = serde_json::from_str(&s)?;
        if data["id"] != self.seq || data["v"] != 1 {
            return Err(std::io::Error::other("protocol"));
        }
        Ok(data)
    }
}
impl Drop for Engine {
    fn drop(&mut self) {
        drop(self.child.stdin.take());
        let _ = self.child.wait();
    }
}
#[derive(Default)]
struct State(Mutex<Option<Engine>>);
fn call(app: &tauri::AppHandle, op: &str, args: Value) -> Result<Value, String> {
    let state = app.state::<State>();
    let mut guard = state.0.lock().map_err(|_| "engine")?;
    if guard.is_none() {
        let path = app
            .path()
            .resource_dir()
            .map_err(|_| "engine")?
            .join("engine/engine.exe");
        *guard = Some(Engine::start(path).map_err(|_| "engine")?);
    }
    match guard.as_mut().unwrap().request(op, args) {
        Ok(data) => match data["error"].as_str() {
            Some(code) => Err(code.into()),
            None => Ok(data["result"].clone()),
        },
        Err(_) => {
            *guard = None;
            Err("engine".into())
        }
    }
}
#[tauri::command]
async fn request(app: tauri::AppHandle, op: String, args: Value) -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(move || match op.as_str() {
        "connect" => match rfd::FileDialog::new().pick_folder() {
            Some(path) => call(&app, "connect", json!({"path":path})),
            None => Ok(Value::Null),
        },
        "enqueue" => {
            let tokens = args["tokens"].as_array().ok_or("invalid_operation")?;
            let paths = {
                let state = app.state::<Mutex<Pending>>();
                let mut queue = state.lock().map_err(|_| "engine")?;
                tokens
                    .iter()
                    .map(|token| {
                        queue
                            .paths
                            .remove(&token.as_u64().ok_or("invalid_operation")?)
                            .ok_or("invalid_operation")
                    })
                    .collect::<Result<Vec<_>, _>>()?
            };
            call(&app, "enqueue", json!({"paths":paths}))
        }
        "pick" => match rfd::FileDialog::new()
            .add_filter(
                "Документы (PDF, DOCX, Markdown, TXT)",
                &["pdf", "docx", "md", "markdown", "txt"],
            )
            .add_filter("PDF", &["pdf"])
            .add_filter("Word (DOCX)", &["docx"])
            .add_filter("Markdown", &["md", "markdown"])
            .add_filter("Текст (TXT)", &["txt"])
            .pick_files()
        {
            Some(paths) => register(&app, paths).map(Value::Array),
            None => Ok(json!([])),
        },
        "discard" => {
            let token = args["token"].as_u64().ok_or("invalid_operation")?;
            app.state::<Mutex<Pending>>()
                .lock()
                .map_err(|_| "engine")?
                .paths
                .remove(&token)
                .ok_or("invalid_operation")?;
            Ok(Value::Null)
        }
        "note" | "edit" | "delete" => {
            let result = call(&app, &op, args)?;
            let _ = app.emit("library-changed", ());
            Ok(result)
        }
        "rename_category" | "related" | "list" | "recent" | "material" | "search" | "status"
        | "disconnect" | "rescan" | "cancel" | "dismiss" => call(&app, &op, args),
        _ => Err("invalid_operation".into()),
    })
    .await
    .map_err(|_| "engine")?
}
#[tauri::command]
async fn pdf(app: tauri::AppHandle, id: String) -> Result<tauri::ipc::Response, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let path = call(&app, "source", json!({"id":id}))?;
        let data =
            std::fs::read(path.as_str().ok_or("invalid_pdf")?).map_err(|_| "FileNotFoundError")?;
        Ok(tauri::ipc::Response::new(data))
    })
    .await
    .map_err(|_| "engine")?
}
fn handle_window_event(
    window: &(impl Manager<tauri::Wry> + Emitter<tauri::Wry>),
    event: &WindowEvent,
) {
    if let WindowEvent::DragDrop(drag) = event {
        match drag {
            DragDropEvent::Enter { .. } => {
                let _ = window.emit("file-hover", true);
            }
            DragDropEvent::Leave => {
                let _ = window.emit("file-hover", false);
            }
            DragDropEvent::Drop { paths, .. } => {
                let _ = window.emit("file-hover", false);
                if let Ok(files) = register(window.app_handle(), paths.clone()) {
                    let _ = window.emit("file-batch", files);
                }
            }
            _ => {}
        }
    }
}

#[cfg(debug_assertions)]
fn test_drop(app: &tauri::App) {
    if std::env::var_os("MEMORA_TEST_DB").is_none()
        || std::env::var("MEMORA_TEST_DROP").as_deref() != Ok("1")
    {
        return;
    }
    let window = app.get_webview_window("main").unwrap();
    std::thread::spawn(move || {
        std::thread::sleep(std::time::Duration::from_secs(4));
        let project = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..");
        let paths = [
            "benchmark/materials/m015 Разбор схемы.pdf",
            "benchmark/materials/m001 Проба муки.txt",
            "logo.svg",
        ]
        .map(|name| project.join(name))
        .to_vec();
        let position = tauri::PhysicalPosition::new(240.0, 250.0);
        handle_window_event(
            &window,
            &WindowEvent::DragDrop(DragDropEvent::Enter {
                paths: paths.clone(),
                position,
            }),
        );
        std::thread::sleep(std::time::Duration::from_millis(750));
        handle_window_event(
            &window,
            &WindowEvent::DragDrop(DragDropEvent::Drop { paths, position }),
        );
    });
}

fn main() {
    let builder = tauri::Builder::default()
        .plugin(quick::plugin())
        .manage(State::default())
        .manage(Mutex::new(Pending::default()))
        .manage(quick::BindingState::default())
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == "quick" {
                    api.prevent_close();
                    let _ = window.emit_to("quick", "quick-hidden", ());
                    let _ = window.hide();
                } else if window.label() == "main" {
                    window.app_handle().exit(0);
                }
            }
            if window.label() == "main" {
                handle_window_event(window, event)
            }
        });
    let builder = builder.setup(|app| {
        quick::setup(app)?;
        #[cfg(debug_assertions)]
        test_drop(app);
        Ok(())
    });
    builder
        .invoke_handler(tauri::generate_handler![
            request,
            pdf,
            quick::shortcut,
            quick::quick_window
        ])
        .build(tauri::generate_context!())
        .expect("Memora")
        .run(|app, event| {
            if let tauri::RunEvent::Exit = event {
                if let Ok(mut engine) = app.state::<State>().0.lock() {
                    engine.take();
                }
            }
        });
}
