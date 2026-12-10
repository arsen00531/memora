#![windows_subsystem = "windows"]
use serde_json::{json, Value};
use std::{
    io::{BufRead, BufReader, Write},
    os::windows::process::CommandExt,
    path::PathBuf,
    process::{Child, ChildStdout, Command, Stdio},
    sync::Mutex,
};
use tauri::Manager;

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
        "pick" => match rfd::FileDialog::new()
            .add_filter("PDF, TXT", &["pdf", "txt"])
            .pick_file()
        {
            Some(path) => call(&app, "import", json!({"path":path})),
            None => Ok(Value::Null),
        },
        "list" | "material" | "search" | "note" | "delete" => call(&app, &op, args),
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
fn main() {
    tauri::Builder::default()
        .manage(State::default())
        .invoke_handler(tauri::generate_handler![request, pdf])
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
