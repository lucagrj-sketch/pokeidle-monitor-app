#!/usr/bin/env python3
"""
PokeIdle Monitor — programa desktop de janela única (somente leitura).

Um executável só: painel, calibração, leitura automática e memória ficam
dentro do programa. Nada abre no navegador.

- Lê o número de gemas de cada conta na tela do IdleDeck (print da região
  calibrada + OCR do próprio Windows) e guarda tudo num banco local.
- Não joga: não clica dentro do jogo, não compra, não vende, não saca.
  O único clique opcional é na aba da conta no IdleDeck, marcado por você
  na calibração, só para trocar de conta e ler.
- A memória fica em %APPDATA%\\PokeIdleMonitor (dados.db + config.json),
  então fechar e abrir o programa não apaga nada e não precisa recalibrar.
- A média de gemas/dia é calculada desde a primeira coleta de cada conta:
  o programa guarda o dia/hora em que coletou pela primeira vez e, a partir
  dali, divide tudo que a conta ganhou (descontando saques e transferências)
  pelos dias passados.
"""

import ctypes
import json
import os
import re
import sqlite3
import shutil
import subprocess
import sys
import threading
import urllib.request
import zipfile
import time
import tkinter as tk
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import messagebox, ttk

META_SAQUE = 1000
USD_POR_GEMA = 0.009  # 1.000 gemas = US$ 9,00 na carteira (taxa de 10% inclusa)

CONTAS_SEED = [
    # nick, nivel, outland, pokemon, vip_ate (genérico; o programa aprende
    # os nicks reais na primeira leitura e guarda só no computador)
    ("conta1", 0, 0, "", ""), ("conta2", 0, 0, "", ""),
    ("conta3", 0, 0, "", ""), ("conta4", 0, 0, "", ""),
]
SAQUES_SEED = []
TRANSFERENCIAS_SEED = []


def pasta_dados():
    if os.environ.get("POKEIDLE_MONITOR_DIR"):
        return Path(os.environ["POKEIDLE_MONITOR_DIR"])
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home())) / "PokeIdleMonitor"
    return Path.home() / ".pokeidle-monitor"


DATA_DIR = pasta_dados()
DB_PATH = DATA_DIR / "dados.db"
CONFIG_PATH = DATA_DIR / "config.json"
CAPTURAS = DATA_DIR / "capturas"
CONFIG_PADRAO = {"leitura_automatica": True, "horario_leitura": "03:30",
                 "titulo_janela": "IdleDeck", "contas": {}}
ESTADO = {"status": "desligado", "ultimo_ciclo": None, "restaurar": False,
          "comando_voz": None}


def agora():
    return datetime.now().replace(microsecond=0)


def iso(dt):
    return dt.isoformat(timespec="seconds")


def fmt(n):
    if n is None:
        return "—"
    if isinstance(n, float) and n != int(n):
        return f"{n:,.1f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{int(n):,}".replace(",", ".")


def usd(n):
    return "US$ " + f"{n:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def data_br(s):
    return "/".join(s[:10].split("-")[::-1]) if s else ""


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if DB_PATH.exists():
        # cópia de segurança diária da memória, guarda as últimas 7
        backup = DATA_DIR / f"dados-backup-{agora():%Y%m%d}.db"
        if not backup.exists():
            shutil.copy2(DB_PATH, backup)
            for velho in sorted(DATA_DIR.glob("dados-backup-*.db"))[:-7]:
                velho.unlink(missing_ok=True)
    CAPTURAS.mkdir(exist_ok=True)
    with db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS contas (
                nick TEXT PRIMARY KEY, nivel INTEGER, outland INTEGER,
                pokemon TEXT, vip_ate TEXT, ultima_leitura TEXT,
                status_leitura TEXT DEFAULT 'aguardando primeira coleta');
            CREATE TABLE IF NOT EXISTS leituras (
                id INTEGER PRIMARY KEY AUTOINCREMENT, nick TEXT, saldo INTEGER,
                ts TEXT, origem TEXT);
            CREATE TABLE IF NOT EXISTS saques (
                id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT, ts TEXT,
                nick TEXT, gemas INTEGER);
            CREATE TABLE IF NOT EXISTS transferencias (
                id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT, ts TEXT,
                de TEXT, para TEXT, saiu INTEGER, chegou INTEGER);
            CREATE TABLE IF NOT EXISTS pendentes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, nick TEXT, saldo INTEGER,
                ts TEXT, motivo TEXT, texto_ocr TEXT);
            CREATE TABLE IF NOT EXISTS meta (chave TEXT PRIMARY KEY, valor TEXT);
        """)
        # apaga leituras erradas em que o ouro foi lido como gemas
        conn.execute("DELETE FROM leituras WHERE saldo > 10000")
        if not conn.execute(
                "SELECT 1 FROM meta WHERE chave='recomeco2_2026_12_25'").fetchone():
            conn.execute("DELETE FROM saques")
            conn.execute("DELETE FROM transferencias")
            conn.execute("DELETE FROM pendentes")
            conn.execute("DELETE FROM leituras")
            conn.execute("INSERT INTO meta VALUES ('recomeco2_2026_12_25','1')")
        if conn.execute("SELECT COUNT(*) FROM contas").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO contas (nick,nivel,outland,pokemon,vip_ate) VALUES (?,?,?,?,?)",
                CONTAS_SEED)
            conn.executemany(
                "INSERT INTO saques (data,ts,nick,gemas) VALUES (?,?,?,?)",
                [(d, d + "T12:00:00", n, g) for d, n, g in SAQUES_SEED])
            conn.executemany(
                "INSERT INTO transferencias (data,ts,de,para,saiu,chegou) VALUES (?,?,?,?,?,?)",
                [(d, d + "T12:00:00", a, b, s, c) for d, a, b, s, c in TRANSFERENCIAS_SEED])


def carregar_config():
    if CONFIG_PATH.exists():
        try:
            return {**CONFIG_PADRAO, **json.loads(CONFIG_PATH.read_text(encoding="utf-8"))}
        except Exception:
            pass
    cfg = dict(CONFIG_PADRAO)
    # Aproveita a calibração da versão anterior (pasta do zip), se existir.
    if os.name == "nt":
        for raiz in (Path.home() / "Downloads", Path.home() / "Desktop",
                     Path.home() / "Documents"):
            try:
                for candidato in raiz.glob("**/monitor-gemas-pokeidle/config.json"):
                    antigo = json.loads(candidato.read_text(encoding="utf-8"))
                    if antigo.get("contas"):
                        cfg["contas"] = antigo["contas"]
                        salvar_config(cfg)
                        return cfg
            except Exception:
                pass
    return cfg


def salvar_config(cfg):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def saldo_atual(conn, nick):
    row = conn.execute(
        "SELECT saldo, ts FROM leituras WHERE nick=? ORDER BY ts DESC, id DESC LIMIT 1",
        (nick,)).fetchone()
    return (row["saldo"], row["ts"]) if row else (None, None)


def primeira_coleta(conn, nick=None):
    if nick:
        row = conn.execute(
            "SELECT MIN(ts) FROM leituras WHERE nick=?", (nick,)).fetchone()
    else:
        row = conn.execute("SELECT MIN(ts) FROM leituras").fetchone()
    return row[0] if row else None


def media_por_dia(conn, nick):
    """Média desde a primeira coleta da conta, descontando saques/transferências."""
    rows = conn.execute(
        "SELECT saldo, ts FROM leituras WHERE nick=? ORDER BY ts, id", (nick,)).fetchall()
    if not rows:
        return None, "aguardando primeira coleta"
    base, ultima = rows[0], rows[-1]
    t_base = datetime.fromisoformat(base["ts"])
    dias = (datetime.fromisoformat(ultima["ts"]) - t_base).total_seconds() / 86400
    if dias < 1:
        return None, f"primeira coleta {data_br(base['ts'])} · juntando dados"
    sacado = conn.execute(
        "SELECT COALESCE(SUM(gemas),0) FROM saques WHERE nick=? AND ts>?",
        (nick, base["ts"])).fetchone()[0]
    saiu = conn.execute(
        "SELECT COALESCE(SUM(saiu),0) FROM transferencias WHERE de=? AND ts>?",
        (nick, base["ts"])).fetchone()[0]
    chegou = conn.execute(
        "SELECT COALESCE(SUM(chegou),0) FROM transferencias WHERE para=? AND ts>?",
        (nick, base["ts"])).fetchone()[0]
    ganho = (ultima["saldo"] - base["saldo"]) + sacado + saiu - chegou
    taxa = round(ganho / dias, 1)
    rotulo = (f"desde {data_br(base['ts'])} ({fmt(round(dias, 1))} dias)"
              if dias >= 1 else f"parcial desde {data_br(base['ts'])}")
    return taxa, rotulo


def resumo():
    cfg = carregar_config()
    with db() as conn:
        contas = []
        for c in conn.execute("SELECT * FROM contas ORDER BY rowid"):
            saldo, ts = saldo_atual(conn, c["nick"])
            taxa, taxa_rotulo = media_por_dia(conn, c["nick"])
            faltam = max(0, META_SAQUE - saldo) if saldo is not None else None
            contas.append({
                "nick": c["nick"], "nivel": c["nivel"], "outland": c["outland"],
                "pokemon": c["pokemon"], "vip_ate": c["vip_ate"], "saldo": saldo,
                "saldo_ts": ts, "taxa_dia": taxa, "taxa_rotulo": taxa_rotulo,
                "faltam": faltam,
                "dias_para_saque": round(faltam / taxa, 1) if faltam and taxa else None,
                "status_leitura": c["status_leitura"],
                "calibrada": c["nick"] in cfg.get("contas", {}),
            })
        conhecidos = [c["saldo"] for c in contas if c["saldo"] is not None]
        taxas = [c["taxa_dia"] for c in contas if c["taxa_dia"] is not None]
        saques = [dict(r) for r in conn.execute("SELECT * FROM saques ORDER BY ts DESC, id DESC")]
        transferencias = [dict(r) for r in conn.execute(
            "SELECT *, (saiu-chegou) AS taxa FROM transferencias ORDER BY ts DESC, id DESC")]
        historico = [dict(r) for r in conn.execute(
            "SELECT * FROM leituras ORDER BY ts DESC, id DESC LIMIT 60")]
        pendentes = [dict(r) for r in conn.execute("SELECT * FROM pendentes ORDER BY id DESC")]
        total_sacado = sum(s["gemas"] for s in saques)
        total_taxas = sum(t["taxa"] for t in transferencias)
        serie = []
        for (data,) in conn.execute(
                "SELECT DISTINCT substr(ts,1,10) FROM leituras ORDER BY 1"):
            saldo_data = 0
            for c in contas:
                row = conn.execute(
                    "SELECT saldo FROM leituras WHERE nick=? AND substr(ts,1,10)<=? "
                    "ORDER BY ts DESC, id DESC LIMIT 1", (c["nick"], data)).fetchone()
                saldo_data += row[0] if row else 0
            serie.append({"data": data, "total": saldo_data + conn.execute(
                "SELECT COALESCE(SUM(gemas),0) FROM saques WHERE data<=?", (data,)).fetchone()[0]
                + conn.execute(
                    "SELECT COALESCE(SUM(saiu-chegou),0) FROM transferencias WHERE data<=?",
                    (data,)).fetchone()[0]})
        return {
            "contas": contas, "total_saldo": sum(conhecidos) if conhecidos else None,
            "contas_coletadas": len(conhecidos),
            "total_taxa_dia": round(sum(taxas), 1) if taxas else None,
            "total_sacado": total_sacado, "total_taxas_transf": total_taxas,
            "acumulado": (sum(conhecidos) + total_sacado + total_taxas) if conhecidos else None,
            "saques": saques, "transferencias": transferencias, "historico": historico,
            "pendentes": pendentes, "serie": serie,
            "primeira_coleta": primeira_coleta(conn),
            "leitor": {"ligado": bool(cfg.get("leitura_automatica")),
                       "intervalo_minutos": cfg.get("intervalo_minutos", 5),
                       "calibradas": len(cfg.get("contas", {})),
                       "status": ESTADO["status"], "ultimo_ciclo": ESTADO["ultimo_ciclo"]},
        }


def registrar_leitura(nick, saldo, origem):
    with db() as conn:
        atual, _ = saldo_atual(conn, nick)
        conn.execute("INSERT INTO leituras (nick,saldo,ts,origem) VALUES (?,?,?,?)",
                     (nick, int(saldo), iso(agora()), origem))
        if not conn.execute("SELECT valor FROM meta WHERE chave='primeira_coleta'").fetchone():
            conn.execute("INSERT INTO meta VALUES ('primeira_coleta', ?)", (iso(agora()),))
        conn.execute(
            "UPDATE contas SET ultima_leitura=?, status_leitura=? WHERE nick=?",
            (iso(agora()), f"{origem}: {fmt(atual)} → {fmt(saldo)}", nick))


# ------------------------------------------------------------------ leitor de tela
PS_CAPTURAR = r"""
param([int]$X, [int]$Y, [int]$W, [int]$H, [string]$Path, [int]$Inverter = 1, [int]$Ampliar = 2)
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class DpiHelper { [DllImport("user32.dll")] public static extern bool SetProcessDPIAware(); }
"@
[void][DpiHelper]::SetProcessDPIAware()
$bmp = New-Object System.Drawing.Bitmap($W, $H)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($X, $Y, 0, 0, (New-Object System.Drawing.Size($W, $H)))
$g.Dispose()
$ampliado = New-Object System.Drawing.Bitmap(($W * $Ampliar), ($H * $Ampliar))
$g2 = [System.Drawing.Graphics]::FromImage($ampliado)
$g2.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::NearestNeighbor
$matriz = New-Object System.Drawing.Imaging.ColorMatrix
if ($Inverter -eq 1) {
    $matriz.Matrix00 = -1; $matriz.Matrix11 = -1; $matriz.Matrix22 = -1
    $matriz.Matrix40 = 1; $matriz.Matrix41 = 1; $matriz.Matrix42 = 1
}
$atributos = New-Object System.Drawing.Imaging.ImageAttributes
$atributos.SetColorMatrix($matriz)
$g2.DrawImage($bmp, (New-Object System.Drawing.Rectangle(0, 0, ($W * $Ampliar), ($H * $Ampliar))),
    0, 0, $W, $H, [System.Drawing.GraphicsUnit]::Pixel, $atributos)
$g2.Dispose()
$ampliado.Save($Path, [System.Drawing.Imaging.ImageFormat]::Png)
$bmp.Dispose(); $ampliado.Dispose()
"""

PS_OCR = r"""
param([string]$Path)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() |
    Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation``1' })[0]
function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}
[Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType = WindowsRuntime] | Out-Null
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) { Write-Error "OCR do Windows indisponivel."; exit 1 }
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
Write-Output $result.Text
"""

PS_LER_PALAVRAS = (
    PS_CAPTURAR
    + PS_OCR.split("param([string]$Path)", 1)[1].replace(
        "Write-Output $result.Text",
        "foreach ($linha in $result.Lines) { foreach ($palavra in $linha.Words) { "
        "$r = $palavra.BoundingRect; "
        "Write-Output ($palavra.Text + '|' + [int]$r.X + '|' + [int]$r.Y + '|' + "
        "[int]$r.Width + '|' + [int]$r.Height) } }"))

PS_OCR_PALAVRAS = PS_OCR.replace(
    "Write-Output $result.Text",
    "foreach ($linha in $result.Lines) { foreach ($palavra in $linha.Words) { "
    "$r = $palavra.BoundingRect; "
    "Write-Output ($palavra.Text + '|' + [int]$r.X + '|' + [int]$r.Y + '|' + "
    "[int]$r.Width + '|' + [int]$r.Height) } }")


def _dpi_aware():
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def tamanho_tela():
    user32 = ctypes.windll.user32
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def titulo_janela_frente():
    user32 = ctypes.windll.user32
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(user32.GetForegroundWindow(), buf, 512)
    return buf.value or ""


def achar_janela_idledeck(titulo_esperado="IdleDeck"):
    """Acha a janela do IdleDeck pelo título, mesmo minimizada ou atrás."""
    user32 = ctypes.windll.user32
    achados = []
    tipo_callback = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def callback(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buf, 512)
            if titulo_esperado.lower() in (buf.value or "").lower():
                achados.append(hwnd)
        return True

    user32.EnumWindows(tipo_callback(callback), 0)
    if not achados:
        return None
    # a janela principal é a maior; overlays/toasts também têm o título
    def area(hwnd):
        _, _, w, h = retangulo_janela(hwnd)
        return w * h
    return max(achados, key=area)


def trazer_para_frente(hwnd):
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    else:
        user32.ShowWindow(hwnd, 5)  # SW_SHOW
    # truque do Alt + AttachThreadInput para o Windows aceitar o foco
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 0x0002, 0)
    frente = user32.GetForegroundWindow()
    thread_frente = user32.GetWindowThreadProcessId(frente, None)
    thread_atual = kernel32.GetCurrentThreadId()
    if thread_frente and thread_frente != thread_atual:
        user32.AttachThreadInput(thread_atual, thread_frente, True)
        user32.SetForegroundWindow(hwnd)
        user32.BringWindowToTop(hwnd)
        user32.AttachThreadInput(thread_atual, thread_frente, False)
    else:
        user32.SetForegroundWindow(hwnd)
        user32.BringWindowToTop(hwnd)
    time.sleep(1.2)


def usuario_ocioso(segundos=60):
    """True se ninguém mexeu no mouse/teclado nos últimos X segundos."""
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(info)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return False
    parado_ms = ctypes.windll.kernel32.GetTickCount() - info.dwTime
    return parado_ms >= segundos * 1000


def clicar(x, y):
    user32 = ctypes.windll.user32

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    antes = POINT()
    user32.GetCursorPos(ctypes.byref(antes))
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.15)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.08)
    user32.mouse_event(0x0004, 0, 0, 0, 0)
    time.sleep(0.2)
    user32.SetCursorPos(antes.x, antes.y)


def _script_ps(nome, conteudo):
    caminho = DATA_DIR / nome
    if not caminho.exists() or caminho.read_text(encoding="utf-8") != conteudo:
        caminho.write_text(conteudo, encoding="utf-8")
    return caminho


def capturar_e_ocr(regiao_rel):
    largura_tela, altura_tela = tamanho_tela()
    x1, y1, x2, y2 = regiao_rel
    x, y = int(x1 * largura_tela), int(y1 * altura_tela)
    w = max(10, int((x2 - x1) * largura_tela))
    h = max(10, int((y2 - y1) * altura_tela))
    destino = CAPTURAS / f"leitura-{int(time.time())}.png"
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(_script_ps("capturar_regiao.ps1", PS_CAPTURAR)),
         "-X", str(x), "-Y", str(y), "-W", str(w), "-H", str(h), "-Path", str(destino)],
        check=True, capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    saida = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(_script_ps("ocr_windows.ps1", PS_OCR)), "-Path", str(destino)],
        check=True, capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    capturas = sorted(CAPTURAS.glob("leitura-*.png"), key=lambda p: p.stat().st_mtime)
    for velha in capturas[:-20]:
        velha.unlink(missing_ok=True)
    return saida.stdout.strip()


def extrair_numero(texto):
    numeros = []
    for candidato in re.findall(r"\d[\d\.\s]*\d|\d", texto or ""):
        limpo = re.sub(r"\D", "", candidato)
        if limpo:
            numeros.append(int(limpo))
    return max(numeros) if numeros else None


def avaliar_leitura(nick, saldo, texto_ocr):
    """Grava direto, sem pedir confirmação. Quem confere é o Lucas."""
    if saldo is not None and saldo > 10000:
        saldo = 0  # número grande é ouro, nunca gemas
    if saldo is None:
        with db() as conn:
            conn.execute("UPDATE contas SET status_leitura=? WHERE nick=?",
                         ("não achei o número das gemas", nick))
        return False
    registrar_leitura(nick, saldo, "leitura automática")
    return True


# ------------------------------------------------------------------ leitura automática sem calibração
# Layout do IdleDeck : nick no topo do painel esquerdo e o
# número de gemas logo abaixo do ouro, ao lado do ícone de gema rosa.
# Regiões relativas à janela do IdleDeck (não à tela).
REGIAO_NICK = (0.165, 0.155, 0.265, 0.198)
REGIAO_GEMAS = (0.170, 0.248, 0.230, 0.285)
def nicks_conhecidos():
    """Nicks reais ficam só no banco local do computador, nunca no código."""
    try:
        with db() as conn:
            return [r[0] for r in conn.execute(
                "SELECT nick FROM contas ORDER BY rowid")
                if not re.fullmatch(r"conta[1-4]", r[0])]
    except Exception:
        return []


ORDEM_CONTAS = []  # preenchida em tempo de execução a partir do banco local
# abas "Conta 1..4" no topo do IdleDeck, relativas à janela 
ABAS_CONTAS = [(0.142, 0.098), (0.185, 0.098), (0.227, 0.098), (0.268, 0.098)]


def retangulo_janela(hwnd):
    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    rect = RECT()
    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def ocr_regiao_janela(hwnd, regiao_rel):
    wx, wy, ww, wh = retangulo_janela(hwnd)
    x1, y1, x2, y2 = regiao_rel
    x, y = int(wx + x1 * ww), int(wy + y1 * wh)
    w = max(10, int((x2 - x1) * ww))
    h = max(10, int((y2 - y1) * wh))
    from PIL import ImageGrab, ImageOps
    import numpy as np
    imagem = ImageGrab.grab(bbox=(x, y, x + w, y + h),
                            all_screens=True).convert("RGB")
    imagem = imagem.resize((imagem.width * 6, imagem.height * 6))
    textos = []
    for img in (imagem, ImageOps.invert(imagem)):
        resultado, _ = _motor_ocr()(np.array(img))
        textos.extend(t for _c, t, _conf in resultado or [])
    return " ".join(textos)


def apertar_ctrl_numero(numero):
    user32 = ctypes.windll.user32
    user32.keybd_event(0x11, 0, 0, 0)                    # Ctrl
    user32.keybd_event(0x30 + numero, 0, 0, 0)           # 1..4
    time.sleep(0.08)
    user32.keybd_event(0x30 + numero, 0, 0x0002, 0)
    user32.keybd_event(0x11, 0, 0x0002, 0)


def nick_do_texto(texto):
    limpo = re.sub(r"[^a-z0-9]", "", (texto or "").lower())
    for nick in sorted(nicks_conhecidos(), key=len, reverse=True):
        if nick.lower() in limpo:
            return nick
    return None


_MOTOR_OCR = None


def _motor_ocr():
    global _MOTOR_OCR
    if _MOTOR_OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        _MOTOR_OCR = RapidOCR()
    return _MOTOR_OCR


def ocr_palavras_janela(hwnd, inverter=True):
    """Fotografa o recorte com as abas e o painel esquerdo e lê as palavras
    com o OCR embutido no programa (RapidOCR). Posições normalizadas pela
    janela inteira."""
    global _MOTOR_OCR
    from PIL import ImageGrab, ImageOps
    wx, wy, ww, wh = retangulo_janela(hwnd)
    rx1, ry1, rx2, ry2 = 0.10, 0.04, 0.37, 0.37
    caixa = (int(wx + rx1 * ww), int(wy + ry1 * wh),
             int(wx + rx2 * ww), int(wy + ry2 * wh))
    imagem = ImageGrab.grab(bbox=caixa, all_screens=True).convert("RGB")
    imagem = imagem.resize((imagem.width * 3, imagem.height * 3))
    if inverter:
        imagem = ImageOps.invert(imagem)
    destino = CAPTURAS / f"janela-{int(time.time() * 1000)}.png"
    imagem.save(destino)
    if _MOTOR_OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        _MOTOR_OCR = RapidOCR()
    resultado, _ = _MOTOR_OCR(str(destino))
    palavras = []
    for caixa_texto, texto, _confianca in resultado or []:
        xs = [ponto[0] for ponto in caixa_texto]
        ys = [ponto[1] for ponto in caixa_texto]
        palavras.append({"texto": texto,
                         "x": rx1 + (min(xs) / 3) / ww,
                         "y": ry1 + (min(ys) / 3) / wh,
                         "w": ((max(xs) - min(xs)) / 3) / ww,
                         "h": ((max(ys) - min(ys)) / 3) / wh})
    capturas = sorted(CAPTURAS.glob("janela-*.png"), key=lambda q: q.stat().st_mtime)
    for velha in capturas[:-10]:
        velha.unlink(missing_ok=True)
    return palavras

def achar_nick_e_gemas(palavras):
    """No painel esquerdo, o nick fica no topo e as gemas são o número da
    linha de baixo do ouro, logo abaixo do nick. Acha os dois pela posição,
    sem depender de coordenada fixa."""
    nick, ancora = None, None
    for palavra in palavras:
        achado = nick_do_texto(palavra["texto"])
        if achado and palavra["x"] < 0.45 and palavra["y"] < 0.40:
            nick, ancora = achado, palavra
            break
    if not ancora:
        return None, None
    candidatos = []
    for palavra in palavras:
        numero = extrair_numero(palavra["texto"])
        if numero is None:
            continue
        if (ancora["x"] - 0.01 <= palavra["x"] <= ancora["x"] + 0.06
                and ancora["y"] + 0.070 <= palavra["y"] <= ancora["y"] + 0.095):
            candidatos.append((palavra["y"], numero, palavra["texto"]))
    if not candidatos:
        return nick, None
    # gemas ficam logo abaixo do ouro, a uma distância fixa do nick;
    # ouro costuma ser número bem maior. Vale o candidato mais perto
    # dessa posição, preferindo número plausível de gemas.
    plausiveis = [c for c in candidatos if c[1] <= 10000]
    if not plausiveis:
        return nick, None
    plausiveis.sort(key=lambda c: abs((c[0] - ancora["y"]) - 0.077))
    return nick, plausiveis[0][1]



ULTIMAS_PALAVRAS_OCR = []
ULTIMO_ERRO_OCR = ""


def ler_gemas_caixa(hwnd):
    """Lê só a caixinha do número das gemas, direto no reconhecedor."""
    wx, wy, ww, wh = retangulo_janela(hwnd)
    from PIL import ImageGrab
    import numpy as np
    caixa = (int(wx + 0.183 * ww), int(wy + 0.262 * wh),
             int(wx + 0.230 * ww), int(wy + 0.292 * wh))
    imagem = ImageGrab.grab(bbox=caixa, all_screens=True).convert("RGB")
    imagem = imagem.resize((imagem.width * 6, imagem.height * 6))
    resultado, _ = _motor_ocr().text_rec([np.array(imagem)])
    if resultado:
        return extrair_numero(resultado[0][0])
    return None


def ler_nick_e_gemas(hwnd):
    """Tenta OCR com cores invertidas e normais, juntando o melhor dos dois."""
    global ULTIMAS_PALAVRAS_OCR, ULTIMO_ERRO_OCR
    melhor = (None, None)
    for inverter in (True, False):
        try:
            palavras = ocr_palavras_janela(hwnd, inverter=inverter)
        except Exception as exc:
            ULTIMO_ERRO_OCR = f"{type(exc).__name__}: {exc}"
            continue
        ULTIMAS_PALAVRAS_OCR = palavras
        nick, saldo = achar_nick_e_gemas(palavras)
        if nick and saldo is not None:
            return nick, saldo
        if nick and melhor[0] is None:
            melhor = (nick, saldo)
    if melhor[0] and melhor[1] is None:
        try:
            gemas = extrair_numero(ocr_regiao_janela(hwnd, REGIAO_GEMAS))
            if gemas is not None:
                return melhor[0], gemas
        except Exception:
            pass
    if melhor[0] is None:
        try:
            texto = ocr_regiao_janela(hwnd, REGIAO_NICK)
            nick = nick_do_texto(texto)
            if nick:
                gemas = extrair_numero(ocr_regiao_janela(hwnd, REGIAO_GEMAS))
                return nick, gemas
            ULTIMO_ERRO_OCR = ULTIMO_ERRO_OCR or f"região do nick leu: {texto!r}"
        except Exception as exc:
            ULTIMO_ERRO_OCR = f"{type(exc).__name__}: {exc}"
    return melhor


def achar_abas_contas(palavras):
    """Acha as abas 'Conta 1..4' no topo do IdleDeck pela posição do texto,
    para clicar no centro exato de cada aba em qualquer tamanho de janela."""
    abas = {}
    ordenadas = sorted(palavras, key=lambda w: (round(w["y"], 2), w["x"]))
    for i, palavra in enumerate(ordenadas):
        if palavra["y"] > 0.16 or palavra["x"] > 0.45:
            continue
        texto = palavra["texto"].lower()
        m = re.search(r"conta\s*([1-4])", texto)
        numero = int(m.group(1)) if m else None
        largura = palavra["w"]
        if numero is None and texto == "conta" and i + 1 < len(ordenadas):
            seguinte = ordenadas[i + 1]
            if seguinte["texto"].strip() in "1234" and abs(seguinte["y"] - palavra["y"]) < 0.02:
                numero = int(seguinte["texto"].strip())
                largura = seguinte["x"] + seguinte["w"] - palavra["x"]
        if numero and numero not in abas:
            abas[numero] = (palavra["x"] + largura / 2, palavra["y"] + palavra["h"] / 2)
    return abas


def procurar_e_abrir_idledeck():
    """Se o IdleDeck estiver fechado, procura o executável e abre."""
    candidatos = []
    for base in [os.environ.get("LOCALAPPDATA", ""), os.environ.get("PROGRAMFILES", ""),
                 os.environ.get("PROGRAMFILES(X86)", "")]:
        if base:
            candidatos += list(Path(base).glob("Programs/**/*[Ii]dle[Dd]eck*.exe"))
            candidatos += list(Path(base).glob("*[Ii]dle[Dd]eck*/*.exe"))
    area = Path.home() / "Desktop"
    candidatos += list(area.glob("*[Ii]dle[Dd]eck*.exe"))
    for exe in candidatos:
        if "uninstall" not in exe.name.lower():
            subprocess.Popen([str(exe)])
            return True
    return False


def ciclo_automatico(trazer_frente=False):
    """Lê as 4 contas sem calibração: Ctrl+1..4 no IdleDeck, OCR do nick
    para saber qual conta é e OCR do número de gemas no painel esquerdo."""
    cfg = carregar_config()
    _dpi_aware()
    titulo_esperado = cfg.get("titulo_janela", "IdleDeck")
    hwnd = achar_janela_idledeck(titulo_esperado)
    if not hwnd and trazer_frente and procurar_e_abrir_idledeck():
        for _ in range(20):
            time.sleep(1)
            hwnd = achar_janela_idledeck(titulo_esperado)
            if hwnd:
                break
    if not hwnd:
        ESTADO["status"] = "não achei a janela do IdleDeck aberta"
        return ("Não achei o IdleDeck aberto nem o programa dele instalado "
                "nos lugares de costume. Abre o IdleDeck uma vez e clica em "
                "Ler agora de novo.")
    janela_anterior = ctypes.windll.user32.GetForegroundWindow()
    if trazer_frente or titulo_esperado.lower() in titulo_janela_frente().lower():
        trazer_para_frente(hwnd)
        time.sleep(0.8)
    else:
        ESTADO["status"] = "aguardando o IdleDeck na frente"
        return "O IdleDeck não estava na frente e você está usando o PC, então não roubei a tela."
    lidas, pendentes, erros, detalhes = 0, 0, [], []
    ordem = cfg.get("ordem_contas") or nicks_conhecidos()
    wx, wy, ww, wh = retangulo_janela(hwnd)
    try:
        with open(DATA_DIR / "leitura.log", "a", encoding="utf-8") as log:
            log.write(f"{iso(agora())} janela={wx},{wy} {ww}x{wh}\n")
    except Exception:
        pass
    try:
        nick_inicial, _ = ler_nick_e_gemas(hwnd)
    except Exception:
        nick_inicial = None
    if nick_inicial not in nicks_conhecidos():
        # pode estar em outro jogo do deck (Valor Idle): clica na linha
        # "Conta 1" do grupo PokeIdle na barra lateral (longe da setinha
        # que fecha o grupo) e confere de novo
        clicar(wx + 0.060 * ww, wy + 0.215 * wh)
        time.sleep(1.8)
        try:
            nick_inicial, _ = ler_nick_e_gemas(hwnd)
        except Exception:
            nick_inicial = None
        if nick_inicial not in nicks_conhecidos():
            ESTADO["status"] = "não confirmei estar no PokeIdle"
            viu = ", ".join(p["texto"] for p in ULTIMAS_PALAVRAS_OCR[:14])
            return ("Não confirmei que você está no PokeIdle dentro do IdleDeck "
                    "(pode estar no Valor Idle). Abre o grupo do PokeIdle, "
                    "entra numa das 4 contas e clica em Ler agora de novo.\n\n"
                    f"O que eu li na tela: {viu or '(nada)'}\n"
                    f"Detalhe: {ULTIMO_ERRO_OCR or 'sem erro'} · janela {ww}x{wh}")
    abas = {}
    mapa = cfg.get("mapa_contas") or {}
    vistos = set()
    linhas = {}
    try:
        linhas = achar_linhas_contas(hwnd)
    except Exception:
        linhas = {}
    for posicao in range(1, 5):
        esperado = mapa.get(str(posicao)) or (
            ordem[posicao - 1] if posicao <= len(ordem) else None)
        # troca pela linha da conta na barra lateral e pela aba de cima
        lx, ly = linhas.get(
            posicao, (0.060, 0.215 + (posicao - 1) * 0.040))
        clicar(wx + lx * ww, wy + ly * wh)
        time.sleep(2.5)
        try:
            nick_lido, saldo = ler_nick_e_gemas(hwnd)
            # caixinha desligada: inventava número na conta zerada
            try:
                with open(DATA_DIR / "leitura.log", "a", encoding="utf-8") as log:
                    palavras_log = "; ".join(
                        f"{q['texto']}@{q['x']:.3f},{q['y']:.3f}"
                        for q in ULTIMAS_PALAVRAS_OCR)
                    log.write(f"conta {posicao} janela={wx},{wy},{ww}x{wh} nick_lido={nick_lido} "
                              f"saldo={saldo} palavras: {palavras_log}\n")
            except Exception:
                pass
            texto = str(saldo) if saldo is not None else ""
            if saldo is None and nick_lido:
                # painel lido e nenhum número na linha das gemas: é zero
                saldo = 0
                texto = "0"
            # a conta é a da posição clicada; o nick lido só confirma
            nick = esperado or nick_lido
            if not nick:
                erros.append(f"conta {posicao}: não reconheci a conta")
                continue
            try:
                textos = [str(w.get("texto", "")) for w in palavras]
                junto = " ".join(textos)
                m_nv = re.search(r"Nv\s*([0-9][0-9.]*)", junto)
                m_out = re.search(r"Outland\s*([0-9])", junto, re.I)
                with db() as conn:
                    if m_nv:
                        conn.execute("UPDATE contas SET nivel=? WHERE nick=?",
                                     (extrair_numero(m_nv.group(1)), nick))
                    if m_out:
                        conn.execute("UPDATE contas SET outland=? WHERE nick=?",
                                     (int(m_out.group(1)), nick))
            except Exception:
                pass
            if avaliar_leitura(nick, saldo, texto):
                lidas += 1
                detalhes.append(f"{nick}: {fmt(saldo)}")
            else:
                pendentes += 1
                detalhes.append(f"{nick}: conferir ({texto or 'sem número'})")
        except Exception as exc:
            erros.append(f"conta {posicao}: {exc}")
    if janela_anterior and janela_anterior != hwnd:
        trazer_para_frente(janela_anterior)
    ESTADO["status"] = "lendo normalmente"
    ESTADO["ultimo_ciclo"] = iso(agora())
    resumo = f"Leitura feita: {lidas} conta(s) atualizada(s)"
    if detalhes:
        resumo += " — " + " · ".join(detalhes)
    if pendentes:
        resumo += f". {pendentes} para conferir no programa"
    if erros:
        resumo += ". Erros: " + "; ".join(erros)
    return resumo + "."


def ciclo_leitura(trazer_frente=False):
    cfg = carregar_config()
    if True:  # leitura automática sempre; calibração antiga ignorada
        return ciclo_automatico(trazer_frente=trazer_frente)
    contas_cfg = cfg.get("contas", {})
    if not contas_cfg:
        ESTADO["status"] = "sem calibração — clique em Calibrar leitura"
        return ESTADO["status"]
    if os.name != "nt":
        ESTADO["status"] = "leitura de tela só funciona no Windows"
        return ESTADO["status"]
    _dpi_aware()
    titulo_esperado = cfg.get("titulo_janela", "IdleDeck")
    janela_anterior = None
    if trazer_frente:
        hwnd = achar_janela_idledeck(titulo_esperado)
        if not hwnd:
            ESTADO["status"] = "não achei a janela do IdleDeck aberta"
            return ("Não achei o IdleDeck aberto no computador. Abre o IdleDeck "
                    "uma vez e clica em Ler agora de novo — depois disso eu "
                    "trago ele pra frente sozinho toda vez.")
        janela_anterior = ctypes.windll.user32.GetForegroundWindow()
        trazer_para_frente(hwnd)
    titulo = titulo_janela_frente()
    if titulo_esperado.lower() not in titulo.lower():
        ESTADO["status"] = f"aguardando o IdleDeck na frente (janela atual: {titulo or '?'})"
        return ("Não li nada: não consegui trazer o IdleDeck pra frente. "
                f"A janela da frente era “{titulo or '?'}”.")
    largura_tela, altura_tela = tamanho_tela()
    lidas, pendentes, erros = 0, 0, []
    for nick, conf in contas_cfg.items():
        aba = conf.get("aba")
        if aba:
            clicar(aba[0] * largura_tela, aba[1] * altura_tela)
            time.sleep(2.5)
            if titulo_esperado.lower() not in titulo_janela_frente().lower():
                ESTADO["status"] = "janela mudou durante a leitura, ciclo interrompido"
                if janela_anterior:
                    trazer_para_frente(janela_anterior)
                return ESTADO["status"]
        try:
            texto = capturar_e_ocr(conf["regiao"])
            if avaliar_leitura(nick, extrair_numero(texto), texto):
                lidas += 1
            else:
                pendentes += 1
        except Exception as exc:
            erros.append(f"{nick}: {exc}")
            with db() as conn:
                conn.execute("UPDATE contas SET status_leitura=? WHERE nick=?",
                             (f"erro na leitura: {exc}", nick))
    ESTADO["status"] = "lendo normalmente"
    ESTADO["ultimo_ciclo"] = iso(agora())
    if janela_anterior:
        trazer_para_frente(janela_anterior)
    resumo = f"Leitura feita: {lidas} conta(s) atualizada(s)"
    if pendentes:
        resumo += f", {pendentes} para conferir no programa"
    if erros:
        resumo += ". Erros: " + "; ".join(erros)
    return resumo + "."


def loop_leitor():
    while True:
        cfg = carregar_config()
        if cfg.get("leitura_automatica"):
            horario = cfg.get("horario_leitura", "03:30")
            if ESTADO.get("status") in ("lendo normalmente", "desligado"):
                ESTADO["status"] = f"leitura diária ligada para as {horario}"
            momento = agora()
            if (momento.strftime("%H:%M") == horario
                    and cfg.get("ultima_leitura_agendada") != momento.strftime("%Y-%m-%d")):
                cfg["ultima_leitura_agendada"] = momento.strftime("%Y-%m-%d")
                salvar_config(cfg)
                try:
                    ciclo_leitura(trazer_frente=True)
                except Exception as exc:
                    ESTADO["status"] = f"erro no ciclo: {exc}"
            time.sleep(20)
        else:
            if ESTADO.get("status") in ("lendo normalmente", "desligado") or \
                    str(ESTADO.get("status", "")).startswith("leitura diária"):
                ESTADO["status"] = "desligado"
            time.sleep(3)


# ------------------------------------------------------------------ janela do programa
AZUL, AZUL2 = "#4256c9", "#4b5fd9"
TERRA, FUNDO, PAINEL, PAINEL2 = "#c97a52", "#3b4cc0", "#3a241c", "#4a2f22"
ROSA, AMARELO, VERDE, TEXTO, SUAVE = "#ff5da2", "#ffd83d", "#7ee787", "#fff6e8", "#f0c9a8"


def instalar_atualizacao_zip(tag, url, base=None):
    """Baixa o zip da versão nova e instala numa pasta própria da versão,
    sem tocar no programa que está rodando. Devolve o caminho do .exe novo.
    Se qualquer coisa falhar, levanta erro e o programa atual fica intacto."""
    base = Path(base) if base else Path(
        os.environ.get("LOCALAPPDATA", Path.home())) / "PokeIdleMonitorApp"
    destino = base / tag
    zip_path = DATA_DIR / f"atualizacao-{tag}.zip"
    pedido = urllib.request.Request(url, headers={"User-Agent": "PokeIdleMonitor"})
    with urllib.request.urlopen(pedido, timeout=180) as resposta, \
            open(zip_path, "wb") as arquivo:
        esperado = int(resposta.headers.get("Content-Length") or 0)
        shutil.copyfileobj(resposta, arquivo, 1 << 16)
    if zip_path.stat().st_size < 5_000_000 or (
            esperado and zip_path.stat().st_size != esperado):
        zip_path.unlink(missing_ok=True)
        raise RuntimeError("download incompleto, tente de novo")
    if destino.exists():
        shutil.rmtree(destino)
    destino.mkdir(parents=True)
    with zipfile.ZipFile(zip_path) as z:
        if z.testzip() is not None:
            raise RuntimeError("arquivo de atualização corrompido")
        z.extractall(destino)
    zip_path.unlink(missing_ok=True)
    candidatos = list(destino.rglob("PokeIdleMonitor.exe"))
    if not candidatos or candidatos[0].stat().st_size < 1_000_000:
        raise RuntimeError("não achei o programa dentro da atualização")
    return candidatos[0]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        _dpi_aware()
        self.title("PokeIdle Monitor — Painel de gemas")
        self.geometry("1180x970")
        self.minsize(1040, 740)
        self.configure(bg=FUNDO)
        self.refs = {}
        self.assinaturas = {}
        self._montar()
        self.atualizar()
        self.after(2000, self._poll)

    # ---------- construção ----------
    def _montar(self):
        cab = tk.Frame(self, bg=AZUL, height=70)
        cab.pack(fill="x")
        cab.pack_propagate(False)
        for i in range(30):
            tk.Frame(cab, bg=AZUL2 if i % 2 else AZUL, width=40, height=70).place(x=i * 40, y=0)
        gema = tk.Canvas(cab, width=52, height=52, bg=AZUL, highlightthickness=0)
        gema.place(x=18, y=9)
        gema.create_polygon(26, 4, 46, 20, 26, 48, 6, 20, fill=ROSA, outline="#2b1626", width=3)
        gema.create_polygon(26, 4, 36, 20, 26, 48, 16, 20, fill="#ff8fbc", outline="")
        tk.Label(cab, text="Painel de gemas", bg=AZUL, fg=TEXTO,
                 font=("Segoe UI", 25, "bold")).place(x=82, y=5)
        self.lbl_sub = tk.Label(cab, text="", bg=AZUL, fg=SUAVE, font=("Segoe UI", 11))
        self.lbl_sub.place(x=84, y=42)

        barra = tk.Frame(self, bg=FUNDO)
        barra.pack(fill="x", padx=14, pady=7)
        self.btn_calibrar = self._botao(barra, "Calibrar (opcional)", self.calibrar)
        self.btn_calibrar.pack(side="left", padx=(0, 8))
        self.btn_leitor = self._botao(barra, "Ligar leitura automática", self.alternar_leitor)
        self.btn_leitor.pack(side="left", padx=(0, 8))
        self._botao(barra, "Ler agora", self.ler_agora).pack(side="left", padx=(0, 8))
        self.btn_voz = self._botao(barra, "🎤 Falar comando", self.falar_comando, cor="#2e9e6b")
        self.btn_voz.pack(side="left", padx=(0, 8))
        self._botao(barra, "Atualizar programa", self.atualizar_programa,
                    cor="#2e7e9e").pack(side="left", padx=(0, 14))
        tk.Label(barra, text="leitura diária às", bg=FUNDO, fg=SUAVE).pack(side="left")
        self.ent_horario = tk.Entry(barra, width=6, font=("Segoe UI", 11, "bold"),
                                    bg=PAINEL, fg=TEXTO, insertbackground=TEXTO,
                                    relief="flat", justify="center")
        self.ent_horario.insert(0, carregar_config().get("horario_leitura", "03:30"))
        self.ent_horario.pack(side="left", padx=4)
        self._botao(barra, "Salvar horário", self.salvar_horario).pack(side="left", padx=(0, 14))
        self.lbl_status = tk.Label(barra, text="", bg=FUNDO, fg=AMARELO,
                                   font=("Segoe UI", 10), anchor="w")
        self.lbl_status.pack(side="left", fill="x", expand=True)

        self.frame_pendentes = tk.Frame(self, bg=FUNDO)
        self.frame_pendentes.pack(fill="x", padx=14)

        estilo = ttk.Style(self)
        estilo.theme_use("clam")
        estilo.configure("TNotebook", background=FUNDO, borderwidth=0)
        estilo.configure("TNotebook.Tab", background=PAINEL2, foreground=TEXTO,
                         padding=(18, 8), font=("Segoe UI", 11, "bold"))
        estilo.map("TNotebook.Tab", background=[("selected", TERRA)])
        estilo.configure("Treeview", background=PAINEL, foreground=TEXTO,
                         fieldbackground=PAINEL, rowheight=24, font=("Segoe UI", 10))
        estilo.configure("Treeview.Heading", background=PAINEL2, foreground=TEXTO,
                         font=("Segoe UI", 10, "bold"))
        abas = ttk.Notebook(self)
        self.abas = abas
        abas.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        self.aba_contas = tk.Frame(abas, bg=FUNDO)
        self.aba_registrar = tk.Frame(abas, bg=FUNDO)
        self.aba_historico = tk.Frame(abas, bg=FUNDO)
        abas.add(self.aba_contas, text="Contas")
        abas.add(self.aba_registrar, text="Registrar saque / transferência")
        abas.add(self.aba_historico, text="Histórico")
        self._montar_contas()
        self._montar_registrar()
        self._montar_historico()

    def _botao(self, pai, texto, comando, cor="#b45ce0"):
        return tk.Button(pai, text=texto, command=comando, bg=cor, fg=TEXTO,
                         activebackground="#c97ae8", activeforeground=TEXTO,
                         font=("Segoe UI", 11, "bold"), relief="flat",
                         padx=14, pady=7, cursor="hand2", borderwidth=0)

    def _montar_contas(self):
        totais = tk.Frame(self.aba_contas, bg=TERRA, padx=14, pady=12)
        totais.pack(fill="x", pady=(8, 6))
        self.refs["totais"] = []
        for i, rotulo in enumerate(["Saldo nas 4 contas", "Gemas por dia", "Já sacado"]):
            caixa = tk.Frame(totais, bg=PAINEL, padx=16, pady=10)
            caixa.grid(row=0, column=i, sticky="nsew", padx=5)
            totais.columnconfigure(i, weight=1)
            tk.Label(caixa, text=rotulo, bg=PAINEL, fg=SUAVE,
                     font=("Segoe UI", 10)).pack(anchor="w")
            valor = tk.Label(caixa, text="—", bg=PAINEL,
                             fg=AMARELO if i else TEXTO, font=("Segoe UI", 21, "bold"))
            valor.pack(anchor="w")
            detalhe = tk.Label(caixa, text="", bg=PAINEL, fg=SUAVE, font=("Segoe UI", 10))
            detalhe.pack(anchor="w")
            self.refs["totais"].append((valor, detalhe))

        grade = tk.Frame(self.aba_contas, bg=FUNDO)
        grade.pack(fill="x")
        self.refs["cards"] = {}
        with db() as conn:
            nicks = [r[0] for r in conn.execute("SELECT nick FROM contas ORDER BY rowid")]
        for i, nick in enumerate(nicks):
            fora = tk.Frame(grade, bg=TERRA, padx=12, pady=10)
            fora.grid(row=i // 2, column=i % 2, sticky="nsew", padx=5, pady=5)
            grade.columnconfigure(i % 2, weight=1)
            titulo = tk.Label(fora, text=nick, bg=TERRA, fg=TEXTO,
                              font=("Segoe UI", 16, "bold"))
            titulo.pack(anchor="w")
            dentro = tk.Frame(fora, bg=PAINEL, padx=16, pady=10)
            dentro.pack(fill="both", expand=True)
            saldo = tk.Label(dentro, text="💎 —", bg=PAINEL, fg=TEXTO,
                             font=("Segoe UI", 24, "bold"))
            saldo.pack(anchor="w")
            info = tk.Label(dentro, text="", bg=PAINEL, fg=SUAVE,
                            font=("Segoe UI", 10), justify="left", anchor="w")
            info.pack(anchor="w", fill="x")
            barra = tk.Canvas(dentro, height=12, bg="#1a0f18", highlightthickness=0)
            barra.pack(fill="x", pady=4)
            self.refs["cards"][nick] = {"titulo": titulo, "saldo": saldo,
                                        "info": info, "barra": barra}

        graf = tk.Frame(self.aba_contas, bg=TERRA, padx=10, pady=8)
        graf.pack(fill="both", expand=True, pady=(5, 0))
        tk.Label(graf, text="Gemas acumuladas, por data", bg=TERRA, fg=TEXTO,
                 font=("Segoe UI", 14, "bold")).pack(anchor="w")
        self.canvas_grafico = tk.Canvas(graf, bg=PAINEL, height=105, highlightthickness=0)
        self.canvas_grafico.pack(fill="both", expand=True)

    def _campo(self, pai, rotulo, widget):
        caixa = tk.Frame(pai, bg=PAINEL)
        caixa.pack(side="left", padx=6)
        tk.Label(caixa, text=rotulo, bg=PAINEL, fg=SUAVE, font=("Segoe UI", 10)).pack(anchor="w")
        widget(caixa).pack(ipady=3)
        return caixa

    def _montar_registrar(self):
        with db() as conn:
            nicks = [r[0] for r in conn.execute("SELECT nick FROM contas ORDER BY rowid")]
        fora = tk.Frame(self.aba_registrar, bg=TERRA, padx=10, pady=10)
        fora.pack(fill="x", pady=(12, 0))
        tk.Label(fora, text="Corrigir saldo na mão", bg=TERRA, fg=TEXTO,
                 font=("Segoe UI", 15, "bold")).pack(anchor="w")
        dentro = tk.Frame(fora, bg=PAINEL, padx=14, pady=12)
        dentro.pack(fill="x")
        tk.Label(dentro, text="Se a leitura automática errar ou você quiser adiantar o saldo atual.",
                 bg=PAINEL, fg=SUAVE, font=("Segoe UI", 10)).pack(anchor="w", pady=(0, 10))
        linha = tk.Frame(dentro, bg=PAINEL)
        linha.pack(anchor="w")
        self.manual_conta = ttk.Combobox(linha, values=nicks, width=14, state="readonly")
        self.manual_conta.set(nicks[0])
        self._campo(linha, "Conta", lambda p: self.manual_conta)
        self.manual_saldo = tk.Entry(linha, width=14, bg=PAINEL2, fg=TEXTO, relief="flat")
        self._campo(linha, "Saldo de agora", lambda p: self.manual_saldo)
        self._botao(linha, "Salvar saldo", self.salvar_manual).pack(side="left", padx=10, pady=(16, 0))
        for titulo, ajuda in [
                ("Registrar saque", "O saque sai do saldo sozinho e continua contando como gema ganha. 1.000 gemas = US$ 9,00 na carteira."),
                ("Transferir entre contas", "Venda no market entre as suas contas. Não conta como ganho; a diferença fica registrada como taxa.")]:
            fora = tk.Frame(self.aba_registrar, bg=TERRA, padx=10, pady=10)
            fora.pack(fill="x", pady=(12, 0))
            tk.Label(fora, text=titulo, bg=TERRA, fg=TEXTO,
                     font=("Segoe UI", 15, "bold")).pack(anchor="w")
            dentro = tk.Frame(fora, bg=PAINEL, padx=14, pady=12)
            dentro.pack(fill="x")
            tk.Label(dentro, text=ajuda, bg=PAINEL, fg=SUAVE,
                     font=("Segoe UI", 10)).pack(anchor="w", pady=(0, 10))
            linha = tk.Frame(dentro, bg=PAINEL)
            linha.pack(anchor="w")
            if titulo == "Registrar saque":
                self.saque_conta = ttk.Combobox(linha, values=nicks, width=14, state="readonly")
                self.saque_conta.set(nicks[0])
                self._campo(linha, "Conta", lambda p: self.saque_conta)
                self.saque_gemas = tk.Entry(linha, width=14, bg=PAINEL2, fg=TEXTO, relief="flat")
                self._campo(linha, "Gemas sacadas", lambda p: self.saque_gemas)
                self.saque_data = tk.Entry(linha, width=14, bg=PAINEL2, fg=TEXTO, relief="flat")
                self.saque_data.insert(0, agora().strftime("%Y-%m-%d"))
                self._campo(linha, "Data (ano-mês-dia)", lambda p: self.saque_data)
                self._botao(linha, "Salvar saque", self.salvar_saque).pack(side="left", padx=10, pady=(16, 0))
            else:
                self.transf_de = ttk.Combobox(linha, values=nicks, width=14, state="readonly")
                self.transf_de.set(nicks[0])
                self._campo(linha, "De", lambda p: self.transf_de)
                self.transf_para = ttk.Combobox(linha, values=nicks, width=14, state="readonly")
                self.transf_para.set(nicks[1])
                self._campo(linha, "Para", lambda p: self.transf_para)
                self.transf_saiu = tk.Entry(linha, width=14, bg=PAINEL2, fg=TEXTO, relief="flat")
                self._campo(linha, "Gemas que saíram", lambda p: self.transf_saiu)
                self.transf_chegou = tk.Entry(linha, width=14, bg=PAINEL2, fg=TEXTO, relief="flat")
                self._campo(linha, "Gemas que chegaram", lambda p: self.transf_chegou)
                self.transf_refletido = tk.BooleanVar(value=False)
                tk.Checkbutton(linha, text="saldos já mostram a transferência",
                               variable=self.transf_refletido, bg=PAINEL, fg=SUAVE,
                               selectcolor=PAINEL2, activebackground=PAINEL,
                               activeforeground=TEXTO).pack(side="left", padx=8, pady=(16, 0))
                self._botao(linha, "Salvar transferência",
                            self.salvar_transferencia).pack(side="left", padx=6, pady=(16, 0))

    def _montar_historico(self):
        self.tabelas = {}
        definicoes = [
            ("saques", "Saques", ["Data", "Conta", "Gemas", "Recebido"]),
            ("transferencias", "Transferências", ["Data", "De", "Para", "Saiu", "Chegou", "Taxa"]),
            ("historico", "Histórico de saldos", ["Data", "Conta", "Saldo", "Origem"]),
        ]
        for i, (chave, titulo, colunas) in enumerate(definicoes):
            fora = tk.Frame(self.aba_historico, bg=TERRA, padx=8, pady=8)
            fora.grid(row=0, column=i, sticky="nsew", padx=5, pady=10)
            self.aba_historico.columnconfigure(i, weight=1)
            self.aba_historico.rowconfigure(0, weight=1)
            tk.Label(fora, text=titulo, bg=TERRA, fg=TEXTO,
                     font=("Segoe UI", 13, "bold")).pack(anchor="w")
            tabela = ttk.Treeview(fora, columns=colunas, show="headings", height=18)
            for coluna in colunas:
                tabela.heading(coluna, text=coluna)
                tabela.column(coluna, width=82, anchor="w")
            tabela.pack(fill="both", expand=True)
            self.tabelas[chave] = tabela
            if chave != "historico":
                self._botao(fora, "Apagar selecionado",
                            lambda c=chave: self.apagar_registro(c),
                            cor=PAINEL2).pack(pady=(8, 0))


    # ---------- atualização da tela ----------
    def _poll(self):
        if ESTADO.pop("restaurar", False):
            self.deiconify()
            self.lift()
        comando = ESTADO.pop("comando_voz", None)
        if comando:
            self.executar_comando_voz(comando)
        atualizacao = ESTADO.pop("atualizacao", None)
        if atualizacao:
            self.baixar_atualizacao(*atualizacao)
        aviso = ESTADO.pop("aviso", None)
        if aviso:
            self.deiconify()
            self.lift()
            self.update_idletasks()
            messagebox.showinfo("PokeIdle Monitor", aviso)
            self.update_idletasks()
        self.atualizar()
        self.after(2000, self._poll)

    def atualizar(self):
        r = resumo()
        leitor = r["leitor"]
        if r["primeira_coleta"]:
            dias = (agora() - datetime.fromisoformat(r["primeira_coleta"])).total_seconds() / 86400
            self.lbl_sub.config(
                text=f"Suas 4 contas · coletando desde {data_br(r['primeira_coleta'])} "
                     f"({fmt(round(dias, 1))} dias) · a média por dia conta a partir daí")
        else:
            self.lbl_sub.config(
                text="Suas 4 contas · ainda sem primeira coleta — calibre e ligue a leitura")
        self.btn_leitor.config(
            text="Desligar leitura automática" if leitor["ligado"] else "Ligar leitura automática")
        pass  # horário só muda quando salva
        status = (f"Leitura {'ligada' if leitor['ligado'] else 'desligada'} · "
                  f"{leitor['calibradas']}/4 contas calibradas · {leitor['status']}")
        if leitor["ultimo_ciclo"]:
            status += f" · último ciclo {leitor['ultimo_ciclo'][11:16]}"
        self.lbl_status.config(text=status)

        total, taxa = r["total_saldo"], r["total_taxa_dia"]
        valores = [
            (f"💎 {fmt(total)}",
             f"{usd((total or 0) * USD_POR_GEMA)} com a taxa"
             + (f" · {r['contas_coletadas']}/4 contas coletadas" if r["contas_coletadas"] < 4 else "")),
            (fmt(taxa), f"{usd((taxa or 0) * USD_POR_GEMA)} por dia" if taxa else "juntando dados"),
            (usd(r["total_sacado"] * USD_POR_GEMA), f"{fmt(r['total_sacado'])} gemas"),
        ]
        for (valor, detalhe), (v, d) in zip(self.refs["totais"], valores):
            valor.config(text=v)
            detalhe.config(text=d)

        for i, conta in enumerate(r["contas"]):
            refs = self.refs["cards"][conta["nick"]]
            refs["titulo"].config(
                text=f"{conta['nick']}   ·   Conta {i + 1}"
                     + ("   ·   calibrada" if conta["calibrada"] else ""))
            refs["saldo"].config(text=f"💎 {fmt(conta['saldo'])}")
            if conta["saldo"] is None:
                falta = "aguardando primeira coleta"
            elif conta["faltam"] == 0:
                falta = "pronta para sacar 🎉"
            else:
                falta = f"faltam {fmt(conta['faltam'])} para sacar"
                if conta["dias_para_saque"]:
                    falta += f", cerca de {fmt(conta['dias_para_saque'])} dias"
            refs["info"].config(text=(
                f"Nível {fmt(conta['nivel'])} · Outland {conta['outland']} · "
                f"por dia {fmt(conta['taxa_dia'])} ({conta['taxa_rotulo']})\n"
                f"{falta}\n{conta['pokemon']} · VIP até {data_br(conta['vip_ate'])}\n"
                f"{conta['status_leitura'] or ''}"))
            barra = refs["barra"]
            barra.delete("all")
            largura = max(barra.winfo_width(), 200)
            if conta["saldo"]:
                barra.create_rectangle(0, 0, largura * min(1, conta["saldo"] / META_SAQUE), 12,
                                       fill=VERDE, outline="")

        self._atualizar_pendentes(r["pendentes"])
        self._atualizar_tabelas(r)
        self._desenhar_grafico(r["serie"])

    def _atualizar_pendentes(self, pendentes):
        assinatura = tuple(p["id"] for p in pendentes)
        if self.assinaturas.get("pendentes") == assinatura:
            return
        self.assinaturas["pendentes"] = assinatura
        for filho in self.frame_pendentes.winfo_children():
            filho.destroy()
        for p in pendentes:
            caixa = tk.Frame(self.frame_pendentes, bg="#5c2e1e", padx=12, pady=8)
            caixa.pack(fill="x", pady=(0, 8))
            tk.Label(caixa, bg="#5c2e1e", fg=TEXTO, font=("Segoe UI", 11),
                     text=f"Leitura para conferir: {p['nick']} leu {fmt(p['saldo'])} gemas "
                          f"({p['motivo']}).").pack(side="left")
            self._botao(caixa, "Está certo, salvar",
                        lambda i=p["id"]: self.decidir_pendente(i, True)).pack(side="left", padx=8)
            self._botao(caixa, "Descartar",
                        lambda i=p["id"]: self.decidir_pendente(i, False),
                        cor=PAINEL2).pack(side="left")

    def _atualizar_tabelas(self, r):
        dados = {
            "saques": [(s["id"], [data_br(s["data"]), s["nick"], fmt(s["gemas"]),
                                  usd(s["gemas"] * USD_POR_GEMA)]) for s in r["saques"]],
            "transferencias": [(t["id"], [data_br(t["data"]), t["de"], t["para"],
                                          fmt(t["saiu"]), fmt(t["chegou"]), fmt(t["taxa"])])
                               for t in r["transferencias"]],
            "historico": [(h["id"], [f"{data_br(h['ts'])} {h['ts'][11:16]}", h["nick"],
                                     fmt(h["saldo"]), h["origem"]]) for h in r["historico"]],
        }
        for chave, linhas in dados.items():
            assinatura = tuple(i for i, _ in linhas)
            if self.assinaturas.get(chave) == assinatura:
                continue
            self.assinaturas[chave] = assinatura
            tabela = self.tabelas[chave]
            tabela.delete(*tabela.get_children())
            for id_, valores in linhas:
                tabela.insert("", "end", iid=str(id_), values=valores)

    def _desenhar_grafico(self, serie):
        canvas = self.canvas_grafico
        canvas.delete("all")
        largura, altura = max(canvas.winfo_width(), 400), max(canvas.winfo_height(), 120)
        if not serie:
            canvas.create_text(largura // 2, altura // 2, fill=SUAVE,
                               font=("Segoe UI", 12),
                               text="O gráfico nasce na primeira coleta e cresce com a memória do programa.")
            return
        maximo = max(p["total"] for p in serie) * 1.05 or 1
        pontos = []
        for i, p in enumerate(serie):
            x = 50 + i * (largura - 100) / max(1, len(serie) - 1)
            y = altura - 28 - (p["total"] / maximo) * (altura - 56)
            pontos += [x, y]
        if len(serie) > 1:
            canvas.create_line(*pontos, fill=AMARELO, width=3, smooth=True)
        canvas.create_oval(pontos[-2] - 5, pontos[-1] - 5, pontos[-2] + 5, pontos[-1] + 5,
                           fill=AMARELO, outline="")
        canvas.create_text(largura - 70, 22, fill=TEXTO, font=("Segoe UI", 13, "bold"),
                           text=fmt(serie[-1]["total"]))
        canvas.create_text(70, altura - 12, fill=SUAVE, text=data_br(serie[0]["data"]))
        canvas.create_text(largura - 70, altura - 12, fill=SUAVE,
                           text=data_br(serie[-1]["data"]))

    # ---------- ações ----------
    def _inteiro(self, entrada, rotulo):
        try:
            valor = int(re.sub(r"\D", "", entrada.get()))
        except ValueError:
            messagebox.showwarning("PokeIdle Monitor", f"Preencha {rotulo} com um número.")
            return None
        return valor

    def salvar_manual(self):
        saldo = self._inteiro(self.manual_saldo, "o saldo")
        if saldo is None:
            return
        registrar_leitura(self.manual_conta.get(), saldo, "manual")
        self.manual_saldo.delete(0, "end")
        self.atualizar()

    def salvar_saque(self):
        gemas = self._inteiro(self.saque_gemas, "as gemas sacadas")
        if gemas is None:
            return
        nick, data = self.saque_conta.get(), self.saque_data.get().strip()
        try:
            datetime.strptime(data, "%Y-%m-%d")
        except ValueError:
            messagebox.showwarning("PokeIdle Monitor", "Data no formato ano-mês-dia, ex.: 2026-12-25.")
            return
        with db() as conn:
            conn.execute("INSERT INTO saques (data,ts,nick,gemas) VALUES (?,?,?,?)",
                         (data, iso(agora()), nick, gemas))
            atual, _ = saldo_atual(conn, nick)
        if atual is not None:
            registrar_leitura(nick, max(0, atual - gemas), "saque registrado")
        self.saque_gemas.delete(0, "end")
        self.atualizar()

    def salvar_transferencia(self):
        saiu = self._inteiro(self.transf_saiu, "as gemas que saíram")
        chegou = self._inteiro(self.transf_chegou, "as gemas que chegaram")
        if saiu is None or chegou is None:
            return
        de, para = self.transf_de.get(), self.transf_para.get()
        if de == para:
            messagebox.showwarning("PokeIdle Monitor", "Escolha duas contas diferentes.")
            return
        with db() as conn:
            conn.execute(
                "INSERT INTO transferencias (data,ts,de,para,saiu,chegou) VALUES (?,?,?,?,?,?)",
                (iso(agora())[:10], iso(agora()), de, para, saiu, chegou))
            saldo_de, _ = saldo_atual(conn, de)
            saldo_para, _ = saldo_atual(conn, para)
        if not self.transf_refletido.get():
            if saldo_de is not None:
                registrar_leitura(de, max(0, saldo_de - saiu), "transferência")
            if saldo_para is not None:
                registrar_leitura(para, saldo_para + chegou, "transferência")
        self.transf_saiu.delete(0, "end")
        self.transf_chegou.delete(0, "end")
        self.atualizar()

    def apagar_registro(self, chave):
        tabela = self.tabelas[chave]
        selecionado = tabela.selection()
        if not selecionado:
            messagebox.showinfo("PokeIdle Monitor", "Selecione um registro na tabela primeiro.")
            return
        if not messagebox.askyesno("PokeIdle Monitor", "Apagar esse registro da memória?"):
            return
        with db() as conn:
            conn.execute(f"DELETE FROM {chave} WHERE id=?", (int(selecionado[0]),))
        self.assinaturas.pop(chave, None)
        self.atualizar()

    def decidir_pendente(self, id_, aceitar):
        with db() as conn:
            pendente = conn.execute("SELECT * FROM pendentes WHERE id=?", (id_,)).fetchone()
            conn.execute("DELETE FROM pendentes WHERE id=?", (id_,))
        if pendente and aceitar:
            registrar_leitura(pendente["nick"], pendente["saldo"], "leitura confirmada")
        self.atualizar()

    def alternar_leitor(self):
        cfg = carregar_config()
        cfg["leitura_automatica"] = not cfg.get("leitura_automatica")
        salvar_config(cfg)
        self.atualizar()

    def salvar_horario(self):
        texto = self.ent_horario.get().strip()
        m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", texto)
        if not m:
            messagebox.showwarning("Horário", "Escreve o horário no formato 03:30.")
            return
        cfg = carregar_config()
        cfg["horario_leitura"] = f"{int(m.group(1)):02d}:{m.group(2)}"
        cfg["leitura_automatica"] = True
        salvar_config(cfg)
        ESTADO["status"] = f"leitura diária ligada para as {cfg['horario_leitura']}"
        messagebox.showinfo(
            "Horário salvo",
            f"Pronto: todo dia às {cfg['horario_leitura']} o programa traz o "
            "IdleDeck pra frente, lê as 4 contas sozinho e devolve a tela. "
            "É só deixar o programa aberto.")
        self.atualizar()

    def ler_agora(self, avisar=True):
        if os.name != "nt":
            messagebox.showinfo("PokeIdle Monitor", "A leitura de tela só funciona no Windows.")
            return
        ESTADO["status"] = "lendo agora…"
        self.iconify()

        def tarefa():
            time.sleep(0.6)
            try:
                ESTADO["aviso"] = ciclo_leitura(trazer_frente=True)
            except Exception as exc:
                ESTADO["status"] = f"erro no ciclo: {exc}"
                ESTADO["aviso"] = f"Erro na leitura: {exc}"
            ESTADO["restaurar"] = True

        threading.Thread(target=tarefa, daemon=True).start()

    # ---------- comando de voz ----------
    def falar_comando(self):
        if os.name != "nt":
            messagebox.showinfo("PokeIdle Monitor", "O comando de voz só funciona no Windows.")
            return
        self.btn_voz.config(text="🎤 Ouvindo… fale agora", state="disabled")
        ESTADO["status"] = "ouvindo comando de voz…"

        def tarefa():
            try:
                saida = subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                     str(_script_ps("ouvir_comando.ps1", PS_VOZ))],
                    check=True, capture_output=True, text=True, timeout=30,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                ESTADO["comando_voz"] = saida.stdout.strip()
            except Exception as exc:
                ESTADO["comando_voz"] = f"__erro__:{exc}"

        threading.Thread(target=tarefa, daemon=True).start()

    def executar_comando_voz(self, texto):
        self.btn_voz.config(text="🎤 Falar comando", state="normal")
        if texto.startswith("__erro__"):
            messagebox.showwarning(
                "Comando de voz",
                "Não consegui ouvir. Confira se o microfone está ligado e se o "
                "reconhecimento de voz em português está instalado no Windows.\n\n"
                f"Detalhe: {texto[8:]}")
            return
        if not texto:
            messagebox.showinfo("Comando de voz", "Não ouvi nada. Tenta de novo, falando perto do microfone.")
            return
        comando = interpretar_comando(texto)
        if not comando:
            messagebox.showinfo(
                "Comando de voz",
                f"Ouvi: “{texto}”\n\nNão reconheci esse comando. Exemplos que eu entendo:\n"
                "• “ler agora”\n• “ligar leitura automática” / “desligar leitura”\n"
                "• “saquei mil gemas da conta um”\n"
                "• “transferi trezentas da conta um para a conta dois, chegaram duzentas e cinquenta”\n"
                "• “saldo da conta dois é quatrocentas e cinquenta”\n"
                "• “abrir histórico” · “calibrar”")
            return
        acao = comando["acao"]
        if acao == "ler_agora":
            ESTADO["status"] = f"comando de voz: “{texto}”"
            self.ler_agora(avisar=False)
        elif acao in ("ligar_leitura", "desligar_leitura"):
            cfg = carregar_config()
            cfg["leitura_automatica"] = acao == "ligar_leitura"
            salvar_config(cfg)
            ESTADO["status"] = f"comando de voz: leitura {'ligada' if cfg['leitura_automatica'] else 'desligada'}"
            self.atualizar()
        elif acao == "calibrar":
            self.calibrar()
        elif acao == "aba":
            self.abas.select(comando["aba"])
        elif acao == "saque":
            if messagebox.askyesno(
                    "Confirmar saque",
                    f"Ouvi: “{texto}”\n\nRegistrar saque de {fmt(comando['gemas'])} gemas "
                    f"da conta {comando['nick']}?"):
                with db() as conn:
                    conn.execute("INSERT INTO saques (data,ts,nick,gemas) VALUES (?,?,?,?)",
                                 (iso(agora())[:10], iso(agora()),
                                  comando["nick"], comando["gemas"]))
                    atual, _ = saldo_atual(conn, comando["nick"])
                if atual is not None:
                    registrar_leitura(comando["nick"],
                                      max(0, atual - comando["gemas"]), "saque por voz")
                self.atualizar()
        elif acao == "transferencia":
            chegou = comando["chegou"]
            if chegou is None:
                messagebox.showinfo(
                    "Comando de voz",
                    f"Ouvi: “{texto}”\n\nFaltou dizer quantas gemas chegaram. "
                    "Exemplo: “transferi trezentas da conta um para a conta dois, "
                    "chegaram duzentas e cinquenta”.")
                return
            if messagebox.askyesno(
                    "Confirmar transferência",
                    f"Ouvi: “{texto}”\n\nRegistrar transferência de {fmt(comando['saiu'])} "
                    f"gemas de {comando['de']} para {comando['para']}, "
                    f"chegando {fmt(chegou)}?"):
                with db() as conn:
                    conn.execute(
                        "INSERT INTO transferencias (data,ts,de,para,saiu,chegou) "
                        "VALUES (?,?,?,?,?,?)",
                        (iso(agora())[:10], iso(agora()), comando["de"],
                         comando["para"], comando["saiu"], chegou))
                    saldo_de, _ = saldo_atual(conn, comando["de"])
                    saldo_para, _ = saldo_atual(conn, comando["para"])
                if saldo_de is not None:
                    registrar_leitura(comando["de"],
                                      max(0, saldo_de - comando["saiu"]), "transferência por voz")
                if saldo_para is not None:
                    registrar_leitura(comando["para"], saldo_para + chegou,
                                      "transferência por voz")
                self.atualizar()
        elif acao == "saldo":
            if messagebox.askyesno(
                    "Confirmar saldo",
                    f"Ouvi: “{texto}”\n\nSalvar saldo da {comando['nick']} "
                    f"como {fmt(comando['saldo'])} gemas?"):
                registrar_leitura(comando["nick"], comando["saldo"], "saldo por voz")
                self.atualizar()

    # ---------- atualizar pelo GitHub ----------
    def atualizar_programa(self):
        ESTADO["status"] = "procurando atualização…"

        def tarefa():
            try:
                pedido = urllib.request.Request(
                    "https://api.github.com/repos/lucagrj-sketch/pokeidle-monitor-app/releases/latest",
                    headers={"Accept": "application/vnd.github+json",
                             "User-Agent": "PokeIdleMonitor"})
                with urllib.request.urlopen(pedido, timeout=20) as resposta:
                    release = json.load(resposta)
                asset = next((a for a in release.get("assets", [])
                              if a["name"] == "PokeIdleMonitor.zip"), None)
                if not asset:
                    ESTADO["aviso"] = "Não achei o programa na última versão do GitHub."
                    return
                cfg = carregar_config()
                if cfg.get("versao_instalada") == release["tag_name"]:
                    ESTADO["aviso"] = f"Você já está na versão mais nova ({release['tag_name']})."
                    ESTADO["status"] = "programa atualizado"
                    return
                ESTADO["atualizacao"] = (release["tag_name"], asset["browser_download_url"])
            except Exception as exc:
                ESTADO["aviso"] = (f"Não consegui procurar atualização: {exc}\n\n"
                                   "Se o repositório estiver privado, o programa "
                                   "não consegue baixar sozinho.")
                ESTADO["status"] = "erro ao procurar atualização"

        threading.Thread(target=tarefa, daemon=True).start()

    def baixar_atualizacao(self, tag, url):
        if not messagebox.askyesno(
                "Atualização disponível",
                f"Tem uma versão nova do programa ({tag}).\n\n"
                "Baixar e atualizar agora? A versão nova instala numa pasta "
                "própria, sem apagar a atual, e abre sozinha. Sua memória, "
                "horário e contas continuam salvos."):
            return
        ESTADO["status"] = f"baixando atualização {tag}…"

        def tarefa():
            try:
                exe_novo = instalar_atualizacao_zip(tag, url)
                cfg = carregar_config()
                cfg["versao_instalada"] = tag
                salvar_config(cfg)
                # atalho na área de trabalho apontando pra versão nova
                atalho = Path.home() / "Desktop" / "PokeIdle Monitor.lnk"
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     "$s=(New-Object -ComObject WScript.Shell).CreateShortcut("
                     f"'{atalho}'); $s.TargetPath='{exe_novo}'; "
                     f"$s.WorkingDirectory='{exe_novo.parent}'; $s.Save()"],
                    capture_output=True, timeout=30,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                bat = DATA_DIR / "abrir-nova-versao.bat"
                bat.write_text(
                    "@echo off\r\n"
                    "timeout /t 2 /nobreak >nul\r\n"
                    f'start "" "{exe_novo}"\r\n', encoding="utf-8")
                subprocess.Popen(["cmd", "/c", str(bat)],
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.after(300, self.destroy)
            except Exception as exc:
                ESTADO["aviso"] = (f"Erro ao baixar a atualização: {exc}\n\n"
                                   "O programa atual continua intacto.")
                ESTADO["status"] = "erro na atualização"

        threading.Thread(target=tarefa, daemon=True).start()

    # ---------- calibração dentro do programa ----------
    def calibrar(self):
        if os.name != "nt":
            messagebox.showinfo("PokeIdle Monitor", "A calibração só roda no Windows, com o IdleDeck aberto.")
            return
        messagebox.showinfo(
            "Calibrar leitura",
            "Deixe o IdleDeck aberto do jeito que ele fica normalmente.\n\n"
            "Ao clicar em OK, este programa minimiza e você tem 5 segundos para "
            "deixar o IdleDeck na frente. Depois é só seguir as instruções na tela, "
            "conta por conta. Isso é uma vez só: fica salvo na memória do programa.")
        self.iconify()
        self.after(5000, self._abrir_calibracao)

    def _abrir_calibracao(self):
        _dpi_aware()
        with db() as conn:
            nicks = [r[0] for r in conn.execute("SELECT nick FROM contas ORDER BY rowid")]
        cfg = carregar_config()
        cfg.setdefault("contas", {})
        largura_tela, altura_tela = tamanho_tela()
        janela = tk.Toplevel(self)
        janela.attributes("-fullscreen", True)
        janela.attributes("-topmost", True)
        janela.attributes("-alpha", 0.35)
        canvas = tk.Canvas(janela, bg="black", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        estado = {"i": 0, "etapa": "aba", "inicio": None, "ret": None}

        def instrucao():
            canvas.delete("texto")
            nick = nicks[estado["i"]]
            if estado["etapa"] == "aba":
                msg = (f"Conta {estado['i'] + 1}/{len(nicks)}: {nick}\n"
                       "Clique onde você clica para ABRIR essa conta no IdleDeck.\n"
                       "Se ela já fica visível junto das outras, aperte Esc.")
            else:
                msg = (f"Conta {estado['i'] + 1}/{len(nicks)}: {nick}\n"
                       "Arraste um retângulo bem justo em volta SÓ do número de gemas dela.")
            canvas.create_text(largura_tela // 2, 80, text=msg, fill="white",
                               font=("Segoe UI", 20, "bold"), justify="center", tags="texto")

        def terminar(salvou):
            janela.destroy()
            self.deiconify()
            self.lift()
            if salvou:
                cfg["leitura_automatica"] = True
                cfg["modo_automatico"] = False  # calibração manual passa a valer
                salvar_config(cfg)
                messagebox.showinfo(
                    "Calibração salva",
                    "Pronto, calibração salva na memória do programa e leitura automática ligada.\n\n"
                    "Deixe o IdleDeck na frente um minutinho para a primeira coleta acontecer.")
            self.atualizar()

        def proxima():
            estado["i"] += 1
            estado["etapa"] = "aba"
            if estado["i"] >= len(nicks):
                terminar(True)
            else:
                instrucao()

        def ao_clicar(event):
            nick = nicks[estado["i"]]
            cfg["contas"].setdefault(nick, {})
            if estado["etapa"] == "aba":
                cfg["contas"][nick]["aba"] = [event.x / largura_tela, event.y / altura_tela]
                estado["etapa"] = "regiao"
                instrucao()
            else:
                estado["inicio"] = (event.x, event.y)

        def ao_arrastar(event):
            if estado["etapa"] == "regiao" and estado["inicio"]:
                if estado["ret"]:
                    canvas.delete(estado["ret"])
                estado["ret"] = canvas.create_rectangle(
                    estado["inicio"][0], estado["inicio"][1], event.x, event.y,
                    outline=ROSA, width=3)

        def ao_soltar(event):
            if estado["etapa"] != "regiao" or not estado["inicio"]:
                return
            x1, y1 = estado["inicio"]
            x2, y2 = event.x, event.y
            estado["inicio"] = None
            if abs(x2 - x1) < 15 or abs(y2 - y1) < 10:
                return
            nick = nicks[estado["i"]]
            cfg["contas"][nick]["regiao"] = [
                min(x1, x2) / largura_tela, min(y1, y2) / altura_tela,
                max(x1, x2) / largura_tela, max(y1, y2) / altura_tela]
            if estado["ret"]:
                canvas.delete(estado["ret"])
                estado["ret"] = None
            proxima()

        def ao_esc(_event):
            if estado["etapa"] == "aba":
                nick = nicks[estado["i"]]
                cfg["contas"].setdefault(nick, {})["aba"] = None
                estado["etapa"] = "regiao"
                instrucao()

        canvas.bind("<ButtonPress-1>", ao_clicar)
        canvas.bind("<B1-Motion>", ao_arrastar)
        canvas.bind("<ButtonRelease-1>", ao_soltar)
        canvas.bind("<ButtonPress-3>", lambda _e: terminar(False))
        janela.bind("<Escape>", ao_esc)
        instrucao()
        janela.focus_force()


# ------------------------------------------------------------------ comando de voz
PS_VOZ = r"""
# Ouve o microfone padrao e devolve o texto reconhecido (reconhecedor do Windows).
Add-Type -AssemblyName System.Speech
$culturas = @("pt-BR", "en-US")
$rec = $null
foreach ($nome in $culturas) {
    try {
        $rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine(
            [System.Globalization.CultureInfo]::new($nome))
        break
    } catch { $rec = $null }
}
if ($null -eq $rec) { Write-Error "Reconhecedor de voz nao instalado no Windows."; exit 1 }
$rec.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
$rec.SetInputToDefaultAudioDevice()
$resultado = $rec.Recognize([System.TimeSpan]::FromSeconds(10))
if ($resultado) { Write-Output $resultado.Text }
$rec.Dispose()
"""

_NUMEROS_PALAVRA = {
    "zero": 0, "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4,
    "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10,
    "onze": 11, "doze": 12, "treze": 13, "catorze": 14, "quinze": 15,
    "dezesseis": 16, "dezessete": 17, "dezoito": 18, "dezenove": 19,
    "vinte": 20, "trinta": 30, "quarenta": 40, "cinquenta": 50,
    "sessenta": 60, "setenta": 70, "oitenta": 80, "noventa": 90,
    "cem": 100, "cento": 100, "duzentos": 200, "duzentas": 200,
    "trezentos": 300, "trezentas": 300, "quatrocentos": 400, "quatrocentas": 400,
    "quinhentos": 500, "quinhentas": 500, "seiscentos": 600, "seiscentas": 600,
    "setecentos": 700, "setecentas": 700, "oitocentos": 800, "oitocentas": 800,
    "novecentos": 900, "novecentas": 900,
}


def _normalizar(texto):
    import unicodedata
    texto = unicodedata.normalize("NFKD", (texto or "").lower())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9 ]", " ", texto).strip()


def _numeros_do_texto(texto_norm):
    """Extrai números falados (dígitos ou por extenso, até dezenas de milhar)."""
    numeros, atual, tem_atual = [], 0, False
    for palavra in texto_norm.split():
        if palavra.isdigit():
            if tem_atual:
                numeros.append(atual)
            numeros.append(int(palavra))
            atual, tem_atual = 0, False
        elif palavra in _NUMEROS_PALAVRA:
            atual += _NUMEROS_PALAVRA[palavra]
            tem_atual = True
        elif palavra == "mil":
            atual = (atual or 1) * 1000
            tem_atual = True
        elif palavra == "e" and tem_atual:
            continue
        else:
            if tem_atual:
                numeros.append(atual)
                atual, tem_atual = 0, False
    if tem_atual:
        numeros.append(atual)
    return numeros


def _contas_do_texto(texto_norm):
    achadas = []
    for nick in nicks_conhecidos():
        for m in re.finditer(r"\b" + re.escape(nick.lower()) + r"\b", texto_norm):
            achadas.append((m.start(), nick))
    numeros = {"um": 1, "dois": 2, "tres": 3, "quatro": 4,
               "1": 1, "2": 2, "3": 3, "4": 4}
    conhecidos = nicks_conhecidos()
    for m in re.finditer(r"conta\s*(um|dois|tres|quatro|1|2|3|4)\b", texto_norm):
        posicao = numeros[m.group(1)]
        if posicao <= len(conhecidos):
            achadas.append((m.start(), conhecidos[posicao - 1]))
    achadas.sort(key=lambda item: item[0])
    resultado = []
    for _, nick in achadas:
        if nick not in resultado:
            resultado.append(nick)
    return resultado

def interpretar_comando(texto):
    """Transforma a fala num comando do programa. Retorna dict ou None."""
    t = _normalizar(texto)
    if not t:
        return None
    contas = _contas_do_texto(t)
    sem_nick = re.sub(r"conta\s*(um|dois|tres|quatro|1|2|3|4)\b", "conta", t)
    numeros = _numeros_do_texto(sem_nick)
    if re.search(r"\b(ler|leia|coleta|coletar|atualiza|atualizar)\b", t):
        return {"acao": "ler_agora"}
    if re.search(r"\b(desliga|desligar|para|parar|pausa)\b.*\bleitura\b|\bleitura\b.*\b(desliga|para)\b", t):
        return {"acao": "desligar_leitura"}
    if re.search(r"\b(liga|ligar|ativa|ativar|comeca|comecar)\b.*\bleitura\b|\bleitura\b.*\b(liga|ativa)\b", t):
        return {"acao": "ligar_leitura"}
    if "calibr" in t:
        return {"acao": "calibrar"}
    if "historico" in t:
        return {"acao": "aba", "aba": 2}
    if "registrar" in t and "saque" not in t and "transfer" not in t:
        return {"acao": "aba", "aba": 1}
    if re.search(r"\bcontas?\b", t) and re.search(r"\b(abrir|abre|mostrar|mostra|ver)\b", t):
        return {"acao": "aba", "aba": 0}
    if re.search(r"\b(saquei|sacar|saque)\b", t) and contas and numeros:
        return {"acao": "saque", "nick": contas[0], "gemas": numeros[0]}
    if re.search(r"\b(transferi|transferir|transferencia|mandei|enviei)\b", t) \
            and len(contas) >= 2 and numeros:
        return {"acao": "transferencia", "de": contas[0], "para": contas[1],
                "saiu": numeros[0],
                "chegou": numeros[1] if len(numeros) > 1 else None}
    if re.search(r"\bsaldo\b", t) and contas and numeros:
        return {"acao": "saldo", "nick": contas[0], "saldo": numeros[0]}
    return None


PAINEL_HTML = '<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><style>\n*{box-sizing:border-box;font-family:\'Segoe UI\',system-ui,sans-serif}\nbody{margin:0;padding:18px;color:#fff6e8;background-color:#4256c9;background-image:linear-gradient(45deg,#4b5fd9 25%,transparent 25%),linear-gradient(-45deg,#4b5fd9 25%,transparent 25%),linear-gradient(45deg,transparent 75%,#4b5fd9 75%),linear-gradient(-45deg,transparent 75%,#4b5fd9 75%);background-size:28px 28px;background-position:0 0,0 14px,14px -14px,-14px 0}\nh1{margin:0;font-size:30px}.sub{opacity:.85;margin:2px 0 14px}\n.bar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}\nbutton{border:0;border-radius:10px;padding:10px 16px;font-weight:700;color:#fff;background:#a855f7;cursor:pointer}\nbutton.verde{background:#22a35a}button.azul{background:#1f7a8c}\n.totais{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:14px}\n.card{background:#c97a52;border-radius:16px;padding:12px;box-shadow:0 4px 14px rgba(0,0,0,.35)}\n.miolo{background:#3a241c;border-radius:12px;padding:14px}\n.rotulo{font-size:13px;opacity:.85}.num{font-size:34px;font-weight:800;margin:4px 0}.amarelo{color:#ffd83d}\n.grade{display:grid;grid-template-columns:1fr 1fr;gap:14px}\n.nome{font-weight:800;font-size:18px;margin:2px 4px 8px}\n.badge{float:right;background:#3a241c;border-radius:8px;padding:2px 8px;font-size:12px}\n.mini{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:10px 0}\n.mini div{background:#4a2f22;border-radius:8px;padding:6px 10px;font-size:13px}\n.barra{height:8px;background:#241423;border-radius:99px;overflow:hidden;margin-top:10px}\n.barra i{display:block;height:100%;background:#7ee787;border-radius:99px}\nsmall{opacity:.85}select,input{border:0;border-radius:8px;padding:9px;margin:4px;background:#4a2f22;color:#fff6e8}\n</style></head><body>\n<h1>💎 Painel de gemas</h1><p class="sub" id="sub">Suas 4 contas</p>\n<div class="bar"><button onclick="ler()">Ler agora</button>\n<button class="verde" onclick="voz()">🎤 Falar comando</button>\n<button class="azul" onclick="atualizar()">Atualizar programa</button></div>\n<div class="totais" id="totais"></div><div class="grade" id="grade"></div>\n<div class="grade" style="margin-top:14px">\n<div class="card"><div class="nome">Registrar saque</div><div class="miolo">\n<select id="saque-conta"></select> <input id="saque-gemas" type="number" placeholder="Gemas sacadas">\n<button onclick="saque()">Salvar saque</button></div></div>\n<div class="card"><div class="nome">Transferir entre contas</div><div class="miolo">\n<select id="tr-de"></select> → <select id="tr-para"></select>\n<input id="tr-saiu" type="number" placeholder="Saiu"> <input id="tr-chegou" type="number" placeholder="Chegou">\n<button onclick="transferencia()">Salvar transferência</button></div></div></div>\n<script>\nasync function carregar(){const d=await window.pywebview.api.dados();\ndocument.getElementById(\'sub\').textContent=d.sub;\ndocument.getElementById(\'totais\').innerHTML=d.totais.map(t=>`<div class="card"><div class="miolo"><div class="rotulo">${t[0]}</div><div class="num ${t[2]?\'amarelo\':\'\'}">${t[1]}</div><small>${t[3]}</small></div></div>`).join(\'\');\nconst ops=d.contas.map(c=>`<option>${c.nick}</option>`).join(\'\');\n[\'saque-conta\',\'tr-de\',\'tr-para\'].forEach(id=>{const el=document.getElementById(id);if(!el.options.length)el.innerHTML=ops});\ndocument.getElementById(\'grade\').innerHTML=d.contas.map((c,i)=>`<div class="card"><div class="nome">${c.nick}<span class="badge">Conta ${i+1}</span></div><div class="miolo"><div class="num">💎 ${c.saldo}</div><div class="mini"><div>Nível<br><b>${c.nivel}</b></div><div>Outland<br><b>${c.outland}</b></div><div>Por dia<br><b>${c.por_dia}</b></div></div><small>${c.detalhe}</small><div class="barra"><i style="width:${c.pct}%"></i></div></div></div>`).join(\'\');}\nasync function ler(){await window.pywebview.api.ler_agora();setTimeout(carregar,8000)}\nasync function voz(){await window.pywebview.api.voz()}\nasync function atualizar(){await window.pywebview.api.atualizar()}\nasync function saque(){await window.pywebview.api.registrar_saque(document.getElementById(\'saque-conta\').value,document.getElementById(\'saque-gemas\').value);carregar()}\nasync function transferencia(){await window.pywebview.api.registrar_transferencia(document.getElementById(\'tr-de\').value,document.getElementById(\'tr-para\').value,document.getElementById(\'tr-saiu\').value,document.getElementById(\'tr-chegou\').value);carregar()}\nwindow.addEventListener(\'pywebviewready\',carregar);setInterval(carregar,30000);\n</script></body></html>\n'


class Ponte:
    def dados(self):
        r = resumo()
        total = r["total_saldo"] or 0
        taxa = r["total_taxa_dia"]
        return {
            "sub": "Suas 4 contas · leitura diária às " + carregar_config().get("horario_leitura", "03:30"),
            "totais": [
                ["Saldo nas 4 contas", f"💎 {fmt(total)}", 0, f"{usd(total * USD_POR_GEMA)} com a taxa"],
                ["Gemas por dia", fmt(taxa) if taxa else "—", 1, "juntando dados" if not taxa else f"{usd(taxa * USD_POR_GEMA)} por dia"],
                ["Já sacado", usd(r["total_sacado"] * USD_POR_GEMA), 1, f"{fmt(r['total_sacado'])} gemas"],
            ],
            "contas": [{
                "nick": c["nick"], "saldo": fmt(c["saldo"] or 0),
                "nivel": fmt(c["nivel"]), "outland": c["outland"],
                "por_dia": fmt(c["taxa_dia"]) if c["taxa_dia"] else "—",
                "detalhe": f"Faltam {fmt(c['faltam'] or 0)} para sacar · {c['pokemon'] or ''}",
                "pct": min(100, (c["saldo"] or 0) / 10),
            } for c in r["contas"]],
        }

    def ler_agora(self):
        threading.Thread(target=ciclo_leitura, daemon=True).start()
        return True

    def registrar_saque(self, nick, gemas):
        with db() as conn:
            conn.execute("INSERT INTO saques (data,ts,nick,gemas) VALUES (?,?,?,?)",
                         (agora().date().isoformat(), iso(agora()), nick, int(gemas)))
        return True

    def registrar_transferencia(self, de, para, saiu, chegou):
        with db() as conn:
            conn.execute("INSERT INTO transferencias (data,ts,de,para,saiu,chegou) "
                         "VALUES (?,?,?,?,?,?)",
                         (agora().date().isoformat(), iso(agora()), de, para,
                          int(saiu), int(chegou)))
        return True

    def voz(self):
        return True

    def atualizar(self):
        def tarefa():
            try:
                pedido = urllib.request.Request(
                    "https://api.github.com/repos/lucagrj-sketch/pokeidle-monitor-app/releases/latest",
                    headers={"Accept": "application/vnd.github+json",
                             "User-Agent": "PokeIdleMonitor"})
                with urllib.request.urlopen(pedido, timeout=20) as resposta:
                    release = json.load(resposta)
                asset = next((a for a in release.get("assets", [])
                              if a["name"] == "PokeIdleMonitor.zip"), None)
                if not asset:
                    return
                exe_novo = instalar_atualizacao_zip(
                    release["tag_name"], asset["browser_download_url"])
                cfg = carregar_config()
                cfg["versao_instalada"] = release["tag_name"]
                salvar_config(cfg)
                bat = DATA_DIR / "abrir-nova-versao.bat"
                bat.write_text("@echo off\r\ntimeout /t 2 /nobreak >nul\r\n"
                               f'start "" "{exe_novo}"\r\n', encoding="utf-8")
                subprocess.Popen(["cmd", "/c", str(bat)],
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                os._exit(0)
            except Exception:
                pass
        threading.Thread(target=tarefa, daemon=True).start()
        return True


def main():
    init_db()
    threading.Thread(target=loop_leitor, daemon=True).start()
    try:
        import webview
        webview.create_window("PokeIdle Monitor — Painel de gemas",
                              html=PAINEL_HTML, js_api=Ponte(),
                              width=1180, height=860)
        webview.start()
    except Exception as exc:
        try:
            with open(DATA_DIR / "tela.log", "a", encoding="utf-8") as log:
                log.write(f"{type(exc).__name__}: {exc}\n")
        except Exception:
            pass
        App().mainloop()


if __name__ == "__main__":
    main()
