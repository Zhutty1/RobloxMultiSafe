"""
RobloxMultiSafe - Gerenciador leve e seguro para múltiplas instâncias do Roblox no Windows.

Edição v1.6.2 BETA — Tema Gótico Preto & Branco:
- NOVO (1.6.2): botão "Fechar todos os Roblox" (encerra só os processos do Roblox Player).
- NOVO (1.6.2): opção "Iniciar com o Windows" (abre já com o modo multi-instância ativado).
- NOVO: atualização ONLINE sem precisar de arquivo .py nem de Python no PC.
  O app consulta a última release do seu repositório no GitHub, baixa o .exe novo,
  confere o hash SHA-256, guarda o antigo como "RobloxMultiSafe.exe.bak" e reabre sozinho.
- NOVO: se o modo multi-instância estava ativo, ele é reativado após a atualização.
- O método antigo (arquivo .py local + PyInstaller) continua disponível em "avançado".
- Contador ao vivo de janelas do Roblox abertas, aviso antes de ativar, log do atualizador.

CONFIGURAÇÃO ÚNICA: edite GITHUB_REPO logo abaixo ("usuario/repositorio").

Princípios de segurança deste programa:
- NÃO pede senha, e-mail, token ou cookie (.ROBLOSECURITY).
- NÃO salva credenciais em nenhum arquivo próprio.
- Só acessa a internet quando VOCÊ clica em "Atualizar", e apenas para o GitHub
  (api.github.com / github.com / CDN de releases do GitHub). Nada é enviado além do pedido de download.
- Só instala se a versão for MAIOR que a atual e o SHA-256 do arquivo baixado conferir.
- NÃO injeta DLLs, NÃO lê nem altera a memória do Roblox.
- Usa apenas a biblioteca padrão do Python (tkinter + ctypes + subprocess + urllib).
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import messagebox, ttk
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

APP_VERSION = "1.6.2"
APP_CHANNEL = "BETA"

IS_WINDOWS = sys.platform == "win32"
IS_FROZEN = getattr(sys, "frozen", False)
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0
APP_DIR = (
    Path(sys.executable).resolve().parent
    if IS_FROZEN
    else Path(__file__).resolve().parent
)
SOURCE_NAME_PATTERN = re.compile(r"^RobloxMultiSafe(?:\s*\(\d+\))?\.py$", re.IGNORECASE)

ERROR_ALREADY_EXISTS = 183
MUTEX_NAME = "ROBLOX_singletonMutex"
EVENT_NAME = "ROBLOX_singletonEvent"
ROBLOX_PROCESS = "RobloxPlayerBeta.exe"

# ---- Atualização online (GitHub Releases) ----
# Troque pelo seu repositório, no formato "usuario/repositorio" (precisa ser público).
GITHUB_REPO = "Zhutty1/RobloxMultiSafe"
ASSET_NAME = "RobloxMultiSafe.exe"  # nome do arquivo anexado em cada release
ALLOWED_UPDATE_HOSTS = {
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
}
MAX_DOWNLOAD_BYTES = 300 * 1024 * 1024
AUTO_ENABLE = "--auto-enable" in sys.argv


def parse_version(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(ver))
    return tuple(int(n) for n in nums) if nums else (0,)


def read_source_version(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        content = path.read_text(encoding="utf-8", errors="ignore")
        match = re.search(r'^APP_VERSION\s*=\s*["\']([^"\']+)["\']', content, re.MULTILINE)
        if match:
            return match.group(1).strip()
    except OSError:
        return None
    return None


def find_latest_source_file() -> tuple[Path | None, str | None]:
    """Procura RobloxMultiSafe.py e variantes como 'RobloxMultiSafe (1).py',
    escolhendo a versão mais alta (e, em empate, o arquivo mais recente)."""
    candidates: list[tuple[tuple[int, ...], float, Path, str]] = []
    try:
        for entry in APP_DIR.iterdir():
            if entry.is_file() and SOURCE_NAME_PATTERN.match(entry.name):
                ver = read_source_version(entry) or "0.0.0"
                mtime = entry.stat().st_mtime
                candidates.append((parse_version(ver), mtime, entry, ver))
    except OSError:
        return None, None

    if not candidates:
        return None, None

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, best_path, best_ver = candidates[0]
    return best_path, best_ver


def clean_pyinstaller_env() -> dict[str, str]:
    """Remove variáveis internas do PyInstaller (_MEIPASS*, _PYI_*, TCL/TK de pasta _MEI)
    para que o atualizador e o novo .exe não tentem carregar a DLL da pasta Temp antiga."""
    env = os.environ.copy()
    for key in list(env.keys()):
        upper = key.upper()
        if upper.startswith("_MEIPASS") or upper.startswith("_PYI_"):
            env.pop(key, None)
        elif upper in {"TCL_LIBRARY", "TK_LIBRARY", "PYTHONPATH", "PYTHONHOME"}:
            if "_MEI" in env.get(key, "").upper():
                env.pop(key, None)
    return env


def count_roblox_instances() -> int:
    """Conta quantos processos do Roblox Player estão abertos (usa o 'tasklist' do Windows)."""
    if not IS_WINDOWS:
        return 0
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {ROBLOX_PROCESS}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    prefix = f'"{ROBLOX_PROCESS.lower()}"'
    return sum(1 for line in result.stdout.splitlines() if line.lower().startswith(prefix))


AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "RobloxMultiSafe"


def autostart_supported() -> bool:
    """Iniciar com o Windows só faz sentido no .exe compilado."""
    return IS_WINDOWS and IS_FROZEN


def is_autostart_enabled() -> bool:
    if not autostart_supported():
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
            value, _ = winreg.QueryValueEx(key, AUTOSTART_NAME)
        return str(Path(sys.executable).resolve()).lower() in str(value).lower()
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    """Liga/desliga a inicialização com o Windows (só na conta do usuário atual, sem admin)."""
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            command = f'"{Path(sys.executable).resolve()}" --auto-enable'
            winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, AUTOSTART_NAME)
            except FileNotFoundError:
                pass


def close_all_roblox() -> bool:
    """Encerra todos os processos do Roblox Player (usa o 'taskkill' do Windows)."""
    if not IS_WINDOWS:
        return False
    try:
        result = subprocess.run(
            ["taskkill", "/F", "/IM", ROBLOX_PROCESS],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


class UpdateError(Exception):
    """Erro amigável (já em português) para mostrar ao usuário."""


def github_repo_configured() -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", GITHUB_REPO)) and not GITHUB_REPO.startswith(
        "SEU_USUARIO"
    )


def _url_allowed(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in ALLOWED_UPDATE_HOSTS


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Só segue redirecionamentos para os hosts do GitHub."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not _url_allowed(newurl):
            raise UpdateError("Redirecionamento para um endereço não permitido. Atualização bloqueada.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(url: str, timeout: int = 20):
    if not _url_allowed(url):
        raise UpdateError("Endereço de atualização não permitido.")
    opener = urllib.request.build_opener(_SafeRedirectHandler)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"RobloxMultiSafe/{APP_VERSION}",
            "Accept": "application/vnd.github+json, application/octet-stream",
        },
    )
    try:
        return opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("Nenhuma versão publicada foi encontrada no repositório.") from exc
        if exc.code in (403, 429):
            raise UpdateError("O GitHub limitou as consultas. Tente novamente em alguns minutos.") from exc
        raise UpdateError(f"O GitHub respondeu com erro {exc.code}.") from exc
    except urllib.error.URLError as exc:
        raise UpdateError("Sem conexão com a internet (ou o GitHub está fora do ar).") from exc
    except OSError as exc:
        raise UpdateError("A conexão demorou demais ou foi interrompida.") from exc


def fetch_latest_release() -> dict:
    """Consulta a última release e devolve versão, link, tamanho e SHA-256 do .exe."""
    if not github_repo_configured():
        raise UpdateError(
            "A atualização online ainda não foi configurada.\n"
            "Edite a linha GITHUB_REPO no topo do arquivo .py (usuario/repositorio)."
        )

    with _open_url(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest") as resp:
        raw = resp.read(2_000_000)
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise UpdateError("Resposta inválida recebida do GitHub.") from exc

    tag = str(data.get("tag_name", ""))
    version = tag.lstrip("vV").strip()
    if not re.fullmatch(r"\d+(?:\.\d+){1,3}", version):
        raise UpdateError(f"A tag da release ({tag!r}) não é um número de versão válido (ex.: v1.6.1).")

    assets = data.get("assets") or []
    exe_asset = next((a for a in assets if a.get("name") == ASSET_NAME), None)
    if exe_asset is None:
        raise UpdateError(f"A release {tag} não contém o arquivo {ASSET_NAME}.")

    url = str(exe_asset.get("browser_download_url", ""))
    if not _url_allowed(url):
        raise UpdateError("O link de download da release não é permitido.")

    sha256 = None
    digest = str(exe_asset.get("digest") or "")
    if digest.lower().startswith("sha256:"):
        candidate = digest[7:].strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", candidate):
            sha256 = candidate

    if sha256 is None:
        hash_asset = next((a for a in assets if a.get("name") == ASSET_NAME + ".sha256"), None)
        if hash_asset and _url_allowed(str(hash_asset.get("browser_download_url", ""))):
            with _open_url(str(hash_asset["browser_download_url"])) as resp:
                text = resp.read(4096).decode("utf-8", errors="ignore")
            match = re.search(r"\b[0-9a-fA-F]{64}\b", text)
            if match:
                sha256 = match.group(0).lower()

    if sha256 is None:
        raise UpdateError(
            "A release não traz o hash SHA-256 do arquivo.\n"
            "Por segurança, não vou instalar. Anexe também o arquivo "
            f"{ASSET_NAME}.sha256 na release."
        )

    notes = " ".join(str(data.get("body") or "").split())
    if len(notes) > 180:
        notes = notes[:177] + "..."

    return {
        "version": version,
        "tag": tag,
        "url": url,
        "size": int(exe_asset.get("size") or 0),
        "sha256": sha256,
        "notes": notes,
    }


def download_release_asset(info: dict, dest: Path, progress_cb=None) -> None:
    """Baixa o .exe para 'dest', confere tamanho, cabeçalho e SHA-256. Apaga se algo falhar."""
    sha = hashlib.sha256()
    done = 0
    last_pct = -1
    try:
        with _open_url(info["url"], timeout=30) as resp:
            total = int(resp.headers.get("Content-Length") or info.get("size") or 0)
            with open(dest, "wb") as fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > MAX_DOWNLOAD_BYTES:
                        raise UpdateError("O arquivo baixado é grande demais. Download cancelado.")
                    fh.write(chunk)
                    sha.update(chunk)
                    if progress_cb and total:
                        pct = int(done * 100 / total)
                        if pct != last_pct:
                            last_pct = pct
                            progress_cb(done, total)

        if info.get("size") and done != info["size"]:
            raise UpdateError("O download veio incompleto. Tente novamente.")
        with open(dest, "rb") as fh:
            if fh.read(2) != b"MZ":
                raise UpdateError("O arquivo baixado não é um executável do Windows.")
        if sha.hexdigest().lower() != info["sha256"].lower():
            raise UpdateError("O hash SHA-256 NÃO confere. O arquivo foi descartado por segurança.")
    except BaseException:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def install_new_executable(new_path: Path, exe: Path | None = None) -> None:
    """Troca o .exe em execução pelo novo. O Windows permite RENOMEAR um .exe em uso,
    então o atual vira '.bak' (rollback) e o novo assume o nome original."""
    exe = (exe or Path(sys.executable)).resolve()
    backup = exe.with_name(exe.name + ".bak")
    try:
        backup.unlink(missing_ok=True)
    except OSError as exc:
        raise UpdateError(f"Não consegui apagar o backup antigo ({backup.name}): {exc}") from exc
    try:
        os.replace(exe, backup)
    except OSError as exc:
        raise UpdateError(
            f"Não consegui preparar a troca do executável: {exc}\n"
            "Se a pasta está no OneDrive ou em 'Program Files', mova o programa para outra pasta."
        ) from exc
    try:
        os.replace(new_path, exe)
    except OSError as exc:
        try:
            os.replace(backup, exe)
        except OSError:
            pass
        raise UpdateError(f"Não consegui instalar o novo executável: {exc}") from exc


def launch_new_instance(auto_enable: bool) -> None:
    """Abre o novo .exe como processo independente (sem herdar variáveis do PyInstaller)."""
    exe = Path(sys.executable).resolve()
    args = [str(exe)] + (["--auto-enable"] if auto_enable else [])
    env = clean_pyinstaller_env()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    flags = (0x00000008 | 0x00000200) if IS_WINDOWS else 0  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    try:
        subprocess.Popen(args, cwd=str(exe.parent), env=env, close_fds=True, creationflags=flags)
    except OSError:
        if IS_WINDOWS:
            os.startfile(str(exe))  # type: ignore[attr-defined]
        else:
            raise


def cleanup_update_leftovers() -> None:
    if not IS_FROZEN:
        return
    exe = Path(sys.executable).resolve()
    try:
        exe.with_name(exe.name + ".new").unlink(missing_ok=True)
    except OSError:
        pass


UPDATER_SCRIPT_TEMPLATE = r'''# -*- coding: utf-8 -*-
"""Janela visual de atualização (0% -> 100%) — Tema Gótico Preto & Branco (roda no %TEMP%)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk

IS_WINDOWS = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0
APP_DIR = Path(sys.argv[1]).resolve()
SELECTED_SRC = Path(sys.argv[2]).resolve()
CANONICAL_SRC = APP_DIR / "RobloxMultiSafe.py"
EXE_FILE = APP_DIR / "RobloxMultiSafe.exe"
EXE_BACKUP = APP_DIR / "RobloxMultiSafe.exe.bak"
LOG_FILE = Path(tempfile.gettempdir()) / "roblox_multisafe_update.log"

BG = "#08080A"
CARD = "#141418"
BORDER = "#3E3E48"
TEXT = "#F4F4F5"
MUTED = "#9E9EA8"
WHITE = "#FFFFFF"
DARK_BTN = "#232329"


def log(msg: str) -> None:
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S") + "  " + msg + "\n")
    except OSError:
        pass


def clean_pyinstaller_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env.keys()):
        upper = key.upper()
        if upper.startswith("_MEIPASS") or upper.startswith("_PYI_"):
            env.pop(key, None)
        elif upper in {"TCL_LIBRARY", "TK_LIBRARY", "PYTHONPATH", "PYTHONHOME"}:
            if "_MEI" in env.get(key, "").upper():
                env.pop(key, None)
    return env


def find_python() -> list[str]:
    for cand in ("py", "python"):
        path = shutil.which(cand)
        if path:
            return [path]
    return [sys.executable]


class UpdaterUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Atualizando RobloxMultiSafe...")
        self.root.geometry("430x225")
        self.root.resizable(False, False)
        self.root.configure(bg=BG)

        self.progress_var = tk.DoubleVar(value=0.0)
        self.pct_var = tk.StringVar(value="0%")
        self.status_var = tk.StringVar(value="Preparando atualização...")
        self.detail_var = tk.StringVar(value="Aguardando o executável antigo fechar...")

        self._build_ui()
        threading.Thread(target=self._run_update, daemon=True).start()

    def _build_ui(self) -> None:
        tk.Label(
            self.root,
            text="✦  RobloxMultiSafe  ✦",
            font=("Georgia", 14, "bold"),
            fg=WHITE,
            bg=BG,
        ).pack(anchor="w", padx=22, pady=(20, 4))

        self.status_lbl = tk.Label(
            self.root,
            textvariable=self.status_var,
            font=("Segoe UI", 9, "bold"),
            fg=TEXT,
            bg=BG,
        )
        self.status_lbl.pack(anchor="w", padx=22)

        card = tk.Frame(
            self.root,
            bg=CARD,
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        card.pack(fill=tk.X, padx=22, pady=(12, 10))

        bar_row = tk.Frame(card, bg=CARD)
        bar_row.pack(fill=tk.X, padx=14, pady=(14, 6))

        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "Gothic.Horizontal.TProgressbar",
            troughcolor=BG,
            background=WHITE,
            bordercolor=BORDER,
            lightcolor=WHITE,
            darkcolor=WHITE,
            thickness=16,
        )

        self.pbar = ttk.Progressbar(
            bar_row,
            orient="horizontal",
            mode="determinate",
            maximum=100,
            variable=self.progress_var,
            style="Gothic.Horizontal.TProgressbar",
        )
        self.pbar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))

        tk.Label(
            bar_row,
            textvariable=self.pct_var,
            font=("Consolas", 10, "bold"),
            fg=WHITE,
            bg=CARD,
            width=5,
            anchor="e",
        ).pack(side=tk.RIGHT)

        tk.Label(
            card,
            textvariable=self.detail_var,
            font=("Segoe UI", 8),
            fg=MUTED,
            bg=CARD,
            wraplength=360,
            justify="left",
        ).pack(anchor="w", padx=14, pady=(0, 12))

        self.close_btn = tk.Button(
            self.root,
            text="Fechar",
            font=("Segoe UI", 9),
            fg=WHITE,
            bg=DARK_BTN,
            activebackground=BORDER,
            activeforeground=WHITE,
            relief=tk.FLAT,
            padx=14,
            pady=4,
            command=self.root.destroy,
        )

    def _set_progress(self, value: float, status: str | None = None, detail: str | None = None) -> None:
        clamped = max(0.0, min(100.0, value))

        def apply() -> None:
            self.progress_var.set(clamped)
            self.pct_var.set(f"{int(round(clamped))}%")
            if status is not None:
                self.status_var.set(status)
            if detail is not None:
                self.detail_var.set(detail)

        self.root.after(0, apply)

    def _fail(self, msg: str) -> None:
        log("FALHA: " + msg.replace("\n", " | "))

        def show() -> None:
            self.status_lbl.configure(fg=MUTED)
            self.status_var.set("Não foi possível concluir a atualização")
            self.detail_var.set(msg + "\n\nLog: " + str(LOG_FILE))
            self.close_btn.pack(side=tk.RIGHT, padx=22, pady=(0, 10))

        self.root.after(0, show)

    def _restore_backup(self) -> None:
        """Se a compilação falhou, devolve o .exe antigo para o lugar."""
        try:
            if EXE_BACKUP.is_file():
                shutil.copy2(EXE_BACKUP, EXE_FILE)
                EXE_BACKUP.unlink(missing_ok=True)
                log("Backup restaurado: o executável antigo foi mantido.")
        except OSError as exc:
            log(f"Não foi possível restaurar o backup: {exc}")

    def _cleanup_self(self) -> None:
        try:
            Path(__file__).unlink(missing_ok=True)
        except OSError:
            pass

    def _run_update(self) -> None:
        log("=== Início da atualização ===")
        clean_env = clean_pyinstaller_env()

        src_to_build = SELECTED_SRC if SELECTED_SRC.is_file() else CANONICAL_SRC
        if not src_to_build.is_file():
            self._fail("Nenhum arquivo RobloxMultiSafe.py foi encontrado na pasta.")
            return
        log(f"Fonte escolhida: {src_to_build}")

        for step in range(1, 16):
            self._set_progress(step, "Preparando atualização...", "Aguardando o executável antigo fechar...")
            time.sleep(0.12)

        if EXE_FILE.exists():
            unlocked = False
            for _ in range(12):
                try:
                    with open(EXE_FILE, "r+b"):
                        unlocked = True
                        break
                except OSError:
                    time.sleep(0.4)
            if not unlocked:
                self._fail(
                    "O arquivo RobloxMultiSafe.exe ainda está em uso (ou bloqueado pelo OneDrive). "
                    "Feche o programa pelo Gerenciador de Tarefas e tente novamente."
                )
                return

            self._set_progress(17, "Protegendo versão atual...", "Criando backup do executável...")
            try:
                shutil.copy2(EXE_FILE, EXE_BACKUP)
                log("Backup criado: RobloxMultiSafe.exe.bak")
            except OSError as exc:
                log(f"Aviso: não foi possível criar o backup ({exc}).")

        py_cmd = find_python()
        log(f"Python usado: {py_cmd}")

        self._set_progress(20, "Verificando ferramentas...", "Conferindo o PyInstaller...")
        check_proc = subprocess.run(
            py_cmd + ["-m", "PyInstaller", "--version"],
            env=clean_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
        if check_proc.returncode != 0:
            self._set_progress(25, "Instalando PyInstaller...", "Preparando dependências...")
            inst = subprocess.run(
                py_cmd + ["-m", "pip", "install", "--upgrade", "pyinstaller"],
                env=clean_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=CREATE_NO_WINDOW,
            )
            if inst.returncode != 0:
                log("pip stderr: " + (inst.stderr or "").strip()[-500:])
                self._restore_backup()
                self._fail("Falha ao instalar o PyInstaller. Verifique sua conexão com a internet.")
                return

        self._set_progress(35, "Compilando nova versão...", f"Usando {src_to_build.name}...")

        cmd = py_cmd + [
            "-m", "PyInstaller",
            "--onefile",
            "--windowed",
            "--clean",
            "--name", "RobloxMultiSafe",
            "--distpath", str(APP_DIR),
            str(src_to_build),
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(APP_DIR),
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            self._restore_backup()
            self._fail(f"Erro ao iniciar compilação: {exc}")
            return

        current = 35.0
        last_line = ""
        if proc.stdout:
            for line in proc.stdout:
                txt = line.strip()
                if txt:
                    last_line = txt
                    log("pyinstaller: " + txt)
                    current = min(87.0, current + 1.2)
                    short = txt if len(txt) <= 58 else txt[:55] + "..."
                    self._set_progress(current, "Compilando nova versão...", short)

        code = proc.wait()
        if code != 0 or not EXE_FILE.is_file():
            hint = last_line if last_line else "Erro desconhecido durante a compilação."
            self._restore_backup()
            self._fail(f"Falha ao atualizar o executável (o antigo foi mantido):\n{hint}")
            return

        self._set_progress(91, "Organizando pasta...", "Atualizando nome padrão do arquivo fonte...")
        try:
            if src_to_build.resolve() != CANONICAL_SRC.resolve():
                shutil.copy2(src_to_build, CANONICAL_SRC)
                src_to_build.unlink(missing_ok=True)
        except OSError:
            pass

        old_helper = APP_DIR / "_atualizar_ui.py"
        if old_helper.exists():
            try:
                old_helper.unlink()
            except OSError:
                pass

        self._set_progress(95, "Finalizando...", "Removendo arquivos temporários...")
        build_dir = APP_DIR / "build"
        spec_file = APP_DIR / "RobloxMultiSafe.spec"
        if build_dir.exists():
            shutil.rmtree(build_dir, ignore_errors=True)
        if spec_file.exists():
            try:
                spec_file.unlink()
            except OSError:
                pass
        try:
            EXE_BACKUP.unlink(missing_ok=True)
        except OSError:
            pass

        log("Atualização concluída com sucesso.")
        self._set_progress(100, "Atualização concluída!", "Abrindo a nova versão...")
        time.sleep(0.6)

        if EXE_FILE.is_file():
            try:
                if IS_WINDOWS:
                    os.startfile(str(EXE_FILE))
                else:
                    subprocess.Popen(
                        [str(EXE_FILE)],
                        cwd=str(APP_DIR),
                        env=clean_pyinstaller_env(),
                        close_fds=True,
                    )
            except OSError:
                pass

        self._cleanup_self()
        self.root.after(150, self.root.destroy)


def main() -> None:
    root = tk.Tk()
    UpdaterUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
'''


def find_pythonw_command() -> list[str] | None:
    if IS_WINDOWS:
        for name in ("pythonw", "pyw"):
            found = shutil.which(name)
            if found:
                return [found]

        local_bin = os.path.join(os.environ.get("LocalAppData", ""), "Python", "bin")
        for exe_name in ("pythonw.exe", "pyw.exe", "python.exe", "py.exe"):
            candidate = os.path.join(local_bin, exe_name)
            if os.path.isfile(candidate):
                return [candidate]

    for name in ("python", "py"):
        found = shutil.which(name)
        if found:
            return [found]

    if not IS_FROZEN:
        return [sys.executable]
    return None


class SingletonGuard:
    """Reserva e libera de forma limpa os objetos singleton do Roblox no Windows."""

    def __init__(self) -> None:
        self._mutex_handle = None
        self._event_handle = None
        self._active = False
        self._kernel32 = None

        if IS_WINDOWS:
            from ctypes import wintypes

            self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            self._kernel32.CreateMutexW.argtypes = [
                wintypes.LPVOID,
                wintypes.BOOL,
                wintypes.LPCWSTR,
            ]
            self._kernel32.CreateMutexW.restype = wintypes.HANDLE

            self._kernel32.CreateEventW.argtypes = [
                wintypes.LPVOID,
                wintypes.BOOL,
                wintypes.BOOL,
                wintypes.LPCWSTR,
            ]
            self._kernel32.CreateEventW.restype = wintypes.HANDLE

            self._kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            self._kernel32.ReleaseMutex.restype = wintypes.BOOL

            self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            self._kernel32.CloseHandle.restype = wintypes.BOOL

    @property
    def active(self) -> bool:
        return self._active

    def enable(self) -> tuple[bool, str]:
        if not IS_WINDOWS or self._kernel32 is None:
            return False, "Este modo só funciona no Windows."

        if self._active:
            return True, "O modo multi-instância já está ativo."

        ctypes.set_last_error(0)
        mutex = self._kernel32.CreateMutexW(None, True, MUTEX_NAME)
        mutex_err = ctypes.get_last_error()

        if not mutex:
            return False, f"Não foi possível criar a trava de proteção (código {mutex_err})."

        if mutex_err == ERROR_ALREADY_EXISTS:
            self._kernel32.CloseHandle(mutex)
            return (
                False,
                "O Roblox (ou outro gerenciador) já está aberto.\n"
                "Feche todas as janelas do Roblox primeiro e clique em Ativar novamente.",
            )

        ctypes.set_last_error(0)
        event = self._kernel32.CreateEventW(None, True, False, EVENT_NAME)
        event_err = ctypes.get_last_error()

        if not event:
            self._kernel32.ReleaseMutex(mutex)
            self._kernel32.CloseHandle(mutex)
            return False, f"Não foi possível reservar o evento de proteção (código {event_err})."

        if event_err == ERROR_ALREADY_EXISTS:
            self._kernel32.CloseHandle(event)
            self._kernel32.ReleaseMutex(mutex)
            self._kernel32.CloseHandle(mutex)
            return (
                False,
                "O Roblox já está em execução.\n"
                "Feche todas as janelas do Roblox primeiro e tente novamente.",
            )

        self._mutex_handle = mutex
        self._event_handle = event
        self._active = True
        return True, "Modo multi-instância ativado! Já pode abrir suas contas."

    def disable(self) -> None:
        if not IS_WINDOWS or self._kernel32 is None:
            self._active = False
            return

        if self._event_handle:
            try:
                self._kernel32.CloseHandle(self._event_handle)
            finally:
                self._event_handle = None

        if self._mutex_handle:
            try:
                self._kernel32.ReleaseMutex(self._mutex_handle)
                self._kernel32.CloseHandle(self._mutex_handle)
            finally:
                self._mutex_handle = None

        self._active = False


class MultiRobloxApp:
    """Interface Gótica Preto & Branco — Minimalista e Segura."""

    BG = "#08080A"
    CARD = "#141418"
    BORDER = "#3E3E48"
    TEXT = "#F4F4F5"
    WHITE = "#FFFFFF"
    MUTED = "#9E9EA8"
    DIM = "#666670"
    DARK_BTN = "#222228"
    DARK_BTN_HOVER = "#32323A"

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.guard = SingletonGuard()

        self._instance_count = 0
        self._stop_event = threading.Event()

        self.root.title(f"RobloxMultiSafe v{APP_VERSION} • {APP_CHANNEL}")
        self.root.geometry("475x505")
        self.root.resizable(False, False)
        self.root.configure(bg=self.BG)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()

        if not IS_WINDOWS:
            self.toggle_btn.configure(state=tk.DISABLED)
            self._set_status("Disponível apenas no Windows", self.MUTED, "◇")
        else:
            threading.Thread(target=self._poll_worker, daemon=True).start()
            self._refresh_count()
            if AUTO_ENABLE:
                self.root.after(1500, lambda: self._auto_enable(6))

    # ---------- contador de instâncias ----------

    def _poll_worker(self) -> None:
        """Thread de fundo: consulta o tasklist a cada 2s sem travar a janela."""
        while not self._stop_event.is_set():
            self._instance_count = count_roblox_instances()
            self._stop_event.wait(2.0)

    def _refresh_count(self) -> None:
        if self._stop_event.is_set():
            return
        n = self._instance_count
        if n == 0:
            text, color = "Janelas do Roblox abertas: 0", self.DIM
        else:
            text, color = f"Janelas do Roblox abertas: {n}", self.WHITE
        self.count_label.configure(text=text, fg=color)
        self.root.after(1000, self._refresh_count)

    # ---------- interface ----------

    def _build_ui(self) -> None:
        tk.Frame(self.root, bg=self.BORDER, height=1).pack(fill=tk.X, padx=24, pady=(18, 0))

        header = tk.Frame(self.root, bg=self.BG)
        header.pack(fill=tk.X, padx=24, pady=(14, 10))

        left = tk.Frame(header, bg=self.BG)
        left.pack(side=tk.LEFT)

        title_row = tk.Frame(left, bg=self.BG)
        title_row.pack(anchor="w")

        tk.Label(
            title_row,
            text="✦ RobloxMultiSafe",
            font=("Georgia", 17, "bold"),
            fg=self.WHITE,
            bg=self.BG,
        ).pack(side=tk.LEFT)

        tk.Label(
            title_row,
            text=f"v{APP_VERSION}",
            font=("Consolas", 8, "bold"),
            fg=self.MUTED,
            bg=self.CARD,
            highlightthickness=1,
            highlightbackground=self.BORDER,
            padx=6,
            pady=2,
        ).pack(side=tk.LEFT, padx=(8, 0), pady=(3, 0))

        tk.Label(
            title_row,
            text=APP_CHANNEL,
            font=("Consolas", 7, "bold"),
            fg=self.BG,
            bg=self.WHITE,
            padx=6,
            pady=2,
        ).pack(side=tk.LEFT, padx=(5, 0), pady=(3, 0))

        tk.Label(
            left,
            text="Múltiplas instâncias no mesmo PC — minimalista & seguro.",
            font=("Segoe UI", 9),
            fg=self.MUTED,
            bg=self.BG,
        ).pack(anchor="w", pady=(3, 0))

        tk.Button(
            header,
            text="↻ Atualizar",
            font=("Segoe UI", 8, "bold"),
            fg=self.TEXT,
            bg=self.DARK_BTN,
            activebackground=self.DARK_BTN_HOVER,
            activeforeground=self.WHITE,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=self.BORDER,
            cursor="hand2",
            padx=10,
            pady=5,
            command=self._on_check_updates,
        ).pack(side=tk.RIGHT, anchor="n", pady=(4, 0))

        card = tk.Frame(
            self.root,
            bg=self.CARD,
            highlightthickness=1,
            highlightbackground=self.BORDER,
        )
        card.pack(fill=tk.X, padx=24, pady=(8, 12))

        status_row = tk.Frame(card, bg=self.CARD)
        status_row.pack(fill=tk.X, padx=18, pady=(18, 4))

        self.dot_label = tk.Label(
            status_row,
            text="◇",
            font=("Georgia", 14, "bold"),
            fg=self.DIM,
            bg=self.CARD,
        )
        self.dot_label.pack(side=tk.LEFT)

        self.status_label = tk.Label(
            status_row,
            text="Multi-Instância: Desativado",
            font=("Georgia", 11, "bold"),
            fg=self.TEXT,
            bg=self.CARD,
        )
        self.status_label.pack(side=tk.LEFT, padx=(10, 0))

        self.count_label = tk.Label(
            card,
            text="Janelas do Roblox abertas: 0",
            font=("Consolas", 9),
            fg=self.DIM,
            bg=self.CARD,
        )
        self.count_label.pack(anchor="w", padx=(46, 0), pady=(0, 10))

        self.toggle_btn = tk.Button(
            card,
            text="ATIVAR MULTI-INSTÂNCIA",
            font=("Segoe UI", 10, "bold"),
            fg=self.BG,
            bg=self.WHITE,
            activebackground="#D4D4D8",
            activeforeground=self.BG,
            relief=tk.FLAT,
            cursor="hand2",
            pady=11,
            command=self._on_toggle,
        )
        self.toggle_btn.pack(fill=tk.X, padx=18, pady=(4, 18))

        tools = tk.Frame(self.root, bg=self.BG)
        tools.pack(fill=tk.X, padx=24, pady=(0, 2))

        self.autostart_var = tk.BooleanVar(value=is_autostart_enabled())
        self.autostart_chk = tk.Checkbutton(
            tools,
            text="Iniciar com o Windows (já ativado)" if autostart_supported() else "Iniciar com o Windows (só no .exe)",
            variable=self.autostart_var,
            command=self._on_autostart_toggle,
            font=("Segoe UI", 9),
            fg=self.MUTED,
            bg=self.BG,
            activebackground=self.BG,
            activeforeground=self.WHITE,
            selectcolor=self.CARD,
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            state=tk.NORMAL if autostart_supported() else tk.DISABLED,
        )
        self.autostart_chk.pack(side=tk.LEFT)

        tk.Button(
            tools,
            text="Fechar todos os Roblox",
            font=("Segoe UI", 8, "bold"),
            fg=self.TEXT,
            bg=self.DARK_BTN,
            activebackground=self.DARK_BTN_HOVER,
            activeforeground=self.WHITE,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=self.BORDER,
            cursor="hand2",
            padx=10,
            pady=4,
            command=self._on_close_all_roblox,
        ).pack(side=tk.RIGHT)

        steps = tk.Frame(self.root, bg=self.BG)
        steps.pack(fill=tk.X, padx=24, pady=(6, 8))

        tk.Label(
            steps,
            text="❖  Como usar",
            font=("Georgia", 10, "bold"),
            fg=self.WHITE,
            bg=self.BG,
        ).pack(anchor="w")

        steps_text = (
            "1. Feche todas as janelas abertas do Roblox.\n"
            "2. Clique em 'ATIVAR MULTI-INSTÂNCIA' acima.\n"
            "3. Entre nas suas contas pelo site oficial em perfis diferentes\n"
            "   do navegador (ou janelas anônimas) e clique em Jogar.\n"
            "4. Mantenha esta janela aberta enquanto estiver jogando.\n"
            "Obs.: funciona com o Roblox instalado pelo site oficial (não a\n"
            "versão da Microsoft Store)."
        )
        tk.Label(
            steps,
            text=steps_text,
            font=("Segoe UI", 9),
            fg=self.MUTED,
            bg=self.BG,
            justify="left",
        ).pack(anchor="w", pady=(5, 0))

        footer = tk.Frame(self.root, bg=self.BG)
        footer.pack(fill=tk.X, padx=24, pady=(10, 12))

        tk.Button(
            footer,
            text="Abrir site oficial do Roblox",
            font=("Segoe UI", 9),
            fg=self.TEXT,
            bg=self.DARK_BTN,
            activebackground=self.DARK_BTN_HOVER,
            activeforeground=self.WHITE,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=self.BORDER,
            cursor="hand2",
            padx=12,
            pady=6,
            command=lambda: webbrowser.open("https://www.roblox.com"),
        ).pack(side=tk.LEFT)

        tk.Label(
            footer,
            text="sem login • sem senhas",
            font=("Consolas", 8),
            fg=self.DIM,
            bg=self.BG,
        ).pack(side=tk.RIGHT)

        tk.Frame(self.root, bg=self.BORDER, height=1).pack(side=tk.BOTTOM, fill=tk.X, padx=24, pady=(0, 10))
        tk.Label(
            self.root,
            text="Não pede senhas nem cookies • Não altera arquivos ou memória do Roblox.",
            font=("Segoe UI", 8),
            fg=self.DIM,
            bg=self.BG,
            justify="center",
        ).pack(side=tk.BOTTOM, pady=(0, 6))

    # ---------- atualização online (GitHub) ----------

    def _restart_app(self, auto_enable: bool) -> None:
        self._stop_event.set()
        self.guard.disable()
        try:
            launch_new_instance(auto_enable)
        except OSError as exc:
            messagebox.showerror(
                "Atualizado, mas não reabriu",
                f"A nova versão foi instalada, porém não consegui reabrir sozinho:\n{exc}\n\n"
                "Abra o programa manualmente.",
            )
        self.root.destroy()

    def _on_check_updates(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("Atualização — RobloxMultiSafe")
        win.geometry("450x335")
        win.resizable(False, False)
        win.configure(bg=self.BG)
        win.transient(self.root)
        win.grab_set()

        ui_queue: queue.Queue = queue.Queue()
        state: dict = {"info": None, "busy": False}

        tk.Label(
            win,
            text=f"✦  Versão em execução: v{APP_VERSION}  •  {APP_CHANNEL}",
            font=("Georgia", 11, "bold"),
            fg=self.WHITE,
            bg=self.BG,
        ).pack(anchor="w", padx=20, pady=(18, 8))

        info_box = tk.Frame(win, bg=self.CARD, highlightthickness=1, highlightbackground=self.BORDER)
        info_box.pack(fill=tk.X, padx=20, pady=(0, 10))

        status_var = tk.StringVar(value="Verificando novas versões no GitHub...")
        status_lbl = tk.Label(
            info_box,
            textvariable=status_var,
            font=("Segoe UI", 9),
            fg=self.TEXT,
            bg=self.CARD,
            wraplength=390,
            justify="left",
        )
        status_lbl.pack(anchor="w", padx=12, pady=12)

        style = ttk.Style()
        style.theme_use("clam")
        style.configure(
            "Gothic.Horizontal.TProgressbar",
            troughcolor=self.BG,
            background=self.WHITE,
            bordercolor=self.BORDER,
            lightcolor=self.WHITE,
            darkcolor=self.WHITE,
            thickness=14,
        )
        pbar = ttk.Progressbar(
            info_box,
            orient="horizontal",
            mode="determinate",
            maximum=100,
            style="Gothic.Horizontal.TProgressbar",
        )

        def set_status(text: str, color: str | None = None) -> None:
            status_var.set(text)
            status_lbl.configure(fg=color or self.TEXT)

        def set_install_enabled(enabled: bool) -> None:
            install_btn.configure(
                state=tk.NORMAL if enabled else tk.DISABLED,
                fg=self.BG if enabled else self.MUTED,
                bg=self.WHITE if enabled else self.DARK_BTN,
            )

        def set_busy(busy: bool) -> None:
            state["busy"] = busy
            widget_state = tk.DISABLED if busy else tk.NORMAL
            close_btn.configure(state=widget_state)
            recheck_btn.configure(state=widget_state)
            adv_btn.configure(state=widget_state)

        def drain() -> None:
            if not win.winfo_exists():
                return
            try:
                while True:
                    job = ui_queue.get_nowait()
                    try:
                        job()
                    except tk.TclError:
                        return
            except queue.Empty:
                pass
            win.after(80, drain)

        def on_check_failed(msg: str) -> None:
            set_busy(False)
            set_install_enabled(False)
            set_status(msg, self.MUTED)

        def on_check_done(info: dict) -> None:
            set_busy(False)
            if parse_version(info["version"]) > parse_version(APP_VERSION):
                state["info"] = info
                size_txt = f" ({info['size'] / 1048576:.1f} MB)" if info["size"] else ""
                lines = [f"Nova versão disponível: v{info['version']}{size_txt}"]
                if info["notes"]:
                    lines.append(info["notes"])
                if not IS_FROZEN:
                    lines.append("A instalação automática só funciona no .exe compilado.")
                set_status("\n".join(lines))
                set_install_enabled(IS_FROZEN and IS_WINDOWS)
            else:
                set_status(f"Você já está na versão mais recente (v{APP_VERSION}) ✓")
                set_install_enabled(False)

        def start_check() -> None:
            if state["busy"]:
                return
            set_busy(True)
            set_install_enabled(False)
            set_status("Verificando novas versões no GitHub...")

            def worker() -> None:
                try:
                    info = fetch_latest_release()
                except UpdateError as exc:
                    msg = str(exc)
                    ui_queue.put(lambda m=msg: on_check_failed(m))
                except Exception as exc:  # noqa: BLE001
                    msg = f"Erro inesperado ao verificar: {exc}"
                    ui_queue.put(lambda m=msg: on_check_failed(m))
                else:
                    ui_queue.put(lambda: on_check_done(info))

            threading.Thread(target=worker, daemon=True).start()

        def on_progress(done: int, total: int) -> None:
            pbar["value"] = done * 100 / total
            set_status(f"Baixando... {done / 1048576:.1f} de {total / 1048576:.1f} MB")

        def on_install_failed(msg: str) -> None:
            pbar.pack_forget()
            set_busy(False)
            set_install_enabled(True)
            set_status(msg, self.MUTED)

        def on_install_done(was_active: bool) -> None:
            pbar["value"] = 100
            set_status("Atualização instalada! Reiniciando o programa...")
            win.after(700, lambda: self._restart_app(was_active))

        def on_install() -> None:
            info = state["info"]
            if not info or state["busy"]:
                return
            confirm = messagebox.askyesno(
                "Instalar atualização",
                f"Baixar e instalar a v{info['version']}?\n\n"
                "O programa vai fechar e reabrir sozinho. Janelas do Roblox já abertas "
                "não são afetadas. A versão atual fica salva como RobloxMultiSafe.exe.bak.",
                parent=win,
            )
            if not confirm:
                return

            set_busy(True)
            set_install_enabled(False)
            pbar["value"] = 0
            pbar.pack(fill=tk.X, padx=12, pady=(0, 12))
            set_status("Iniciando download...")
            was_active = self.guard.active
            exe = Path(sys.executable).resolve()
            new_path = exe.with_name(exe.name + ".new")

            def worker() -> None:
                try:
                    download_release_asset(
                        info,
                        new_path,
                        lambda d, t: ui_queue.put(lambda: on_progress(d, t)),
                    )
                    ui_queue.put(lambda: set_status("Verificado ✓  Instalando..."))
                    install_new_executable(new_path, exe)
                except UpdateError as exc:
                    msg = str(exc)
                    ui_queue.put(lambda m=msg: on_install_failed(m))
                except Exception as exc:  # noqa: BLE001
                    msg = f"Erro inesperado durante a instalação: {exc}"
                    ui_queue.put(lambda m=msg: on_install_failed(m))
                else:
                    ui_queue.put(lambda: on_install_done(was_active))

            threading.Thread(target=worker, daemon=True).start()

        btn_row = tk.Frame(win, bg=self.BG)
        btn_row.pack(fill=tk.X, padx=20, pady=(2, 6))

        close_btn = tk.Button(
            btn_row,
            text="Fechar",
            font=("Segoe UI", 9),
            fg=self.TEXT,
            bg=self.DARK_BTN,
            activebackground=self.DARK_BTN_HOVER,
            activeforeground=self.WHITE,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=self.BORDER,
            cursor="hand2",
            padx=12,
            pady=6,
            command=win.destroy,
        )
        close_btn.pack(side=tk.LEFT)

        install_btn = tk.Button(
            btn_row,
            text="BAIXAR E INSTALAR",
            font=("Segoe UI", 9, "bold"),
            fg=self.MUTED,
            bg=self.DARK_BTN,
            activebackground="#D4D4D8",
            activeforeground=self.BG,
            relief=tk.FLAT,
            cursor="hand2",
            padx=14,
            pady=6,
            state=tk.DISABLED,
            command=lambda: on_install(),
        )
        install_btn.pack(side=tk.RIGHT)

        recheck_btn = tk.Button(
            btn_row,
            text="Verificar de novo",
            font=("Segoe UI", 9),
            fg=self.TEXT,
            bg=self.DARK_BTN,
            activebackground=self.DARK_BTN_HOVER,
            activeforeground=self.WHITE,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=self.BORDER,
            cursor="hand2",
            padx=10,
            pady=6,
            command=lambda: start_check(),
        )
        recheck_btn.pack(side=tk.RIGHT, padx=(0, 8))

        adv_btn = tk.Button(
            win,
            text="Usar um arquivo .py local (avançado)",
            font=("Segoe UI", 8, "underline"),
            fg=self.MUTED,
            bg=self.BG,
            activebackground=self.BG,
            activeforeground=self.WHITE,
            relief=tk.FLAT,
            bd=0,
            cursor="hand2",
            command=lambda: (win.destroy(), self._on_local_update()),
        )
        adv_btn.pack(anchor="w", padx=20, pady=(4, 0))

        tk.Label(
            win,
            text="Conecta apenas ao GitHub, e só quando você clica em verificar.",
            font=("Segoe UI", 8),
            fg=self.DIM,
            bg=self.BG,
        ).pack(anchor="w", padx=20, pady=(6, 0))

        win.protocol("WM_DELETE_WINDOW", lambda: None if state["busy"] else win.destroy())
        drain()
        start_check()

    # ---------- atualização local (arquivo .py) ----------

    def _on_local_update(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("Atualização Local — RobloxMultiSafe")
        win.geometry("450x235")
        win.resizable(False, False)
        win.configure(bg=self.BG)
        win.transient(self.root)
        win.grab_set()

        source_path, source_ver = find_latest_source_file()

        tk.Label(
            win,
            text=f"✦  Versão em execução: v{APP_VERSION}  •  {APP_CHANNEL}",
            font=("Georgia", 11, "bold"),
            fg=self.WHITE,
            bg=self.BG,
        ).pack(anchor="w", padx=20, pady=(18, 8))

        info_box = tk.Frame(
            win,
            bg=self.CARD,
            highlightthickness=1,
            highlightbackground=self.BORDER,
        )
        info_box.pack(fill=tk.X, padx=20, pady=(0, 12))

        if source_path is None or source_ver is None:
            status_txt = (
                "Nenhum 'RobloxMultiSafe.py' (nem com número, ex.: '(1).py')\n"
                "foi encontrado nesta pasta."
            )
            can_update = False
        elif parse_version(source_ver) > parse_version(APP_VERSION):
            status_txt = (
                f"Nova versão detectada: v{source_ver}\n"
                f"Arquivo: {source_path.name}\n"
                "Atualiza automaticamente e mantém sua pasta limpa."
            )
            can_update = True
        elif parse_version(source_ver) == parse_version(APP_VERSION):
            status_txt = (
                f"Arquivo encontrado: {source_path.name} (v{source_ver})\n"
                "Mesma versão em execução. Pode recompilar se fez alterações."
            )
            can_update = True
        else:
            status_txt = (
                f"Arquivo encontrado: {source_path.name} (v{source_ver})\n"
                "Ele é mais antigo que a versão atual em execução."
            )
            can_update = True

        tk.Label(
            info_box,
            text=status_txt,
            font=("Segoe UI", 9),
            fg=self.TEXT if can_update else self.MUTED,
            bg=self.CARD,
            wraplength=390,
            justify="left",
        ).pack(anchor="w", padx=12, pady=12)

        def run_visual_updater() -> None:
            if not IS_WINDOWS:
                messagebox.showinfo("Aviso", "A atualização automática funciona apenas no Windows.", parent=win)
                return
            if source_path is None or not source_path.is_file():
                messagebox.showwarning(
                    "Arquivo não encontrado",
                    "Coloque o novo 'RobloxMultiSafe.py' (pode ter '(1)', '(2)', etc.) na pasta primeiro.",
                    parent=win,
                )
                return

            if source_ver and parse_version(source_ver) < parse_version(APP_VERSION):
                proceed = messagebox.askyesno(
                    "Versão mais antiga",
                    f"O arquivo {source_path.name} é a v{source_ver}, mais antiga que a "
                    f"v{APP_VERSION} em execução.\n\nDeseja continuar mesmo assim?",
                    parent=win,
                )
                if not proceed:
                    return

            py_cmd = find_pythonw_command()
            if not py_cmd:
                messagebox.showerror(
                    "Python não encontrado",
                    "Não encontrei o Python instalado neste PC para recompilar o executável.",
                    parent=win,
                )
                return

            helper_path = Path(tempfile.gettempdir()) / "roblox_multisafe_updater.py"
            try:
                helper_path.write_text(UPDATER_SCRIPT_TEMPLATE, encoding="utf-8")
                subprocess.Popen(
                    py_cmd + [str(helper_path), str(APP_DIR), str(source_path)],
                    cwd=str(APP_DIR),
                    env=clean_pyinstaller_env(),
                    creationflags=CREATE_NO_WINDOW,
                )
            except OSError as exc:
                messagebox.showerror(
                    "Erro ao atualizar",
                    f"Não foi possível iniciar a atualização:\n{exc}",
                    parent=win,
                )
                return

            self._stop_event.set()
            self.guard.disable()
            self.root.after(150, self.root.destroy)

        btn_row = tk.Frame(win, bg=self.BG)
        btn_row.pack(fill=tk.X, padx=20, pady=(4, 14))

        tk.Button(
            btn_row,
            text="Fechar",
            font=("Segoe UI", 9),
            fg=self.TEXT,
            bg=self.DARK_BTN,
            activebackground=self.DARK_BTN_HOVER,
            activeforeground=self.WHITE,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=self.BORDER,
            cursor="hand2",
            padx=12,
            pady=6,
            command=win.destroy,
        ).pack(side=tk.LEFT)

        is_newer = bool(source_ver) and parse_version(source_ver) > parse_version(APP_VERSION)
        tk.Button(
            btn_row,
            text="ATUALIZAR AGORA (0–100%)" if is_newer else "RECOMPILAR (0–100%)",
            font=("Segoe UI", 9, "bold"),
            fg=self.BG if can_update else self.MUTED,
            bg=self.WHITE if can_update else self.DARK_BTN,
            activebackground="#D4D4D8",
            activeforeground=self.BG,
            relief=tk.FLAT,
            cursor="hand2",
            padx=14,
            pady=6,
            state=tk.NORMAL if can_update else tk.DISABLED,
            command=run_visual_updater,
        ).pack(side=tk.RIGHT)

    # ---------- ativar / desativar ----------

    def _set_status(self, text: str, color: str, symbol: str = "◇") -> None:
        self.status_label.configure(text=text, fg=color)
        self.dot_label.configure(text=symbol, fg=color)

    def _on_autostart_toggle(self) -> None:
        wanted = bool(self.autostart_var.get())
        try:
            set_autostart(wanted)
        except OSError as exc:
            self.autostart_var.set(not wanted)
            messagebox.showerror(
                "Não foi possível alterar",
                f"Não consegui mudar a inicialização com o Windows:\n{exc}",
            )
            return
        if wanted:
            messagebox.showinfo(
                "Iniciar com o Windows",
                "Pronto! Ao ligar o PC, o programa abre sozinho já com o modo "
                "multi-instância ativado.\n\nPara desfazer, desmarque esta opção.",
            )

    def _on_close_all_roblox(self) -> None:
        running = count_roblox_instances()
        if running == 0:
            messagebox.showinfo("Fechar Roblox", "Não há nenhuma janela do Roblox aberta.")
            return
        confirm = messagebox.askyesno(
            "Fechar todos os Roblox",
            f"Isso vai encerrar {running} janela(s) do Roblox à força.\n\n"
            "O progresso não salvo nos jogos pode ser perdido. Continuar?",
        )
        if not confirm:
            return
        if close_all_roblox():
            self._instance_count = 0
        else:
            messagebox.showwarning(
                "Não foi possível fechar",
                "Não consegui encerrar todas as janelas. Tente fechar pelo X de cada uma "
                "ou pelo Gerenciador de Tarefas.",
            )

    def _apply_active_ui(self) -> None:
        self._set_status("Multi-Instância: ATIVO", self.WHITE, "◆")
        self.toggle_btn.configure(
            text="DESATIVAR",
            fg=self.WHITE,
            bg=self.DARK_BTN,
            activebackground=self.DARK_BTN_HOVER,
            activeforeground=self.WHITE,
            highlightthickness=1,
            highlightbackground=self.WHITE,
        )

    def _auto_enable(self, tries: int) -> None:
        """Reativa o modo multi-instância após uma atualização (tenta algumas vezes)."""
        if self.guard.active or self._stop_event.is_set():
            return
        ok, _ = self.guard.enable()
        if ok:
            self._apply_active_ui()
        elif tries > 1:
            self.root.after(1000, lambda: self._auto_enable(tries - 1))

    def _on_toggle(self) -> None:
        if not self.guard.active:
            running = count_roblox_instances()
            if running > 0:
                self._set_status("Aviso: Feche o Roblox primeiro", self.MUTED, "◇")
                messagebox.showwarning(
                    "Roblox já está aberto",
                    f"Há {running} janela(s) do Roblox aberta(s).\n\n"
                    "Feche todas pelo X (ou pelo Gerenciador de Tarefas) e clique em "
                    "Ativar novamente. O modo multi-instância precisa ser ligado "
                    "ANTES de abrir o primeiro Roblox.",
                )
                return

            ok, msg = self.guard.enable()
            if ok:
                self._apply_active_ui()
            else:
                self._set_status("Aviso: Feche o Roblox primeiro", self.MUTED, "◇")
                messagebox.showwarning("Não foi possível ativar", msg)
        else:
            self.guard.disable()
            self._set_status("Multi-Instância: Desativado", self.TEXT, "◇")
            self.toggle_btn.configure(
                text="ATIVAR MULTI-INSTÂNCIA",
                fg=self.BG,
                bg=self.WHITE,
                activebackground="#D4D4D8",
                activeforeground=self.BG,
                highlightthickness=0,
            )

    def _on_close(self) -> None:
        self._stop_event.set()
        self.guard.disable()
        self.root.destroy()


def main() -> None:
    cleanup_update_leftovers()
    root = tk.Tk()
    MultiRobloxApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
