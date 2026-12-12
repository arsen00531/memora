"""Exercise the packaged worker using temporary test files only."""
import json
import subprocess
import tempfile
import time
from pathlib import Path


def main():
    with tempfile.TemporaryDirectory(prefix="Memora проверка ") as folder:
        root = Path(folder) / "Пример"
        root.mkdir()
        file = root / "заметки.txt"
        file.write_text("Орбита спутника Юпитера", encoding="utf-8")
        args = ["build/engine/engine.exe", "--db", str(root.parent / "test.sqlite")]
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              encoding="utf-8") as process:
            def call(op, **params):
                msg = dict(id=1, v=1, op=op, args=params)
                process.stdin.write(json.dumps(msg) + "\n")
                process.stdin.flush()
                reply = json.loads(process.stdout.readline())
                assert "error" not in reply, reply.get("error")
                return reply["result"]

            def wait(predicate):
                until = time.monotonic() + 50
                while time.monotonic() < until:
                    if predicate():
                        return
                    time.sleep(.25)
                raise TimeoutError("Sync timeout")

            try:
                call("connect", path=str(root))
                wait(lambda: len(call("list")) == 1)
                result = call("search", query="космос")
                assert result["mode"] == "semantic"
                item = result["hits"][0]
                print("Semantic search ready")
                file.write_text("Весенний посев моркови", encoding="utf-8")
                wait(lambda: (
                    (hits := call("search", query="весенние посадки")["hits"])
                    and hits[0]["excerpt"] == "Весенний посев моркови"
                ))
                hit = call("search", query="весенние посадки")["hits"][0]
                assert hit["id"] == item["id"] and hit["excerpt"] == "Весенний посев моркови"
                assert not call("search", query="Юпитера", mode="fts5")["hits"]
                print("Automatic replacement OK")
                away = root.rename(root.parent / "Недоступно")
                call("rescan")
                wait(lambda: not call("list"))
                for mode in ("semantic", "fts5", "hybrid"):
                    assert not call("search", query="моркови", mode=mode)["hits"]
                src = call("status")["folders"][0]
                assert src["count"] == 1 and not src["online"]
                away.rename(root)
                call("rescan")
                wait(lambda: len(call("list")) == 1)
                assert call("list")[0]["id"] == item["id"]
                call("disconnect", id=src["id"])
                assert not call("list") and file.exists()
                print("Offline exclusion, recovery and disconnect OK")
            finally:
                process.stdin.close()
                process.wait(timeout=10)


if __name__ == "__main__":
    main()
