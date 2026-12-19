# -*- coding: utf-8 -*-
"""Etiquetas QR: imprime em lote so as etiquetas ZPL que tem QR code (Shopee 10x15 cm).
Com contagem semanal de etiquetas (segunda a sabado)."""
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import ttk, filedialog, messagebox
from urllib.parse import urljoin

import requests
from PIL import Image

# O leitor de QR em imagem (zxing-cpp) precisa do "Visual C++ Redistributable" do Windows.
# Se ele nao carregar, o programa abre do mesmo jeito (antes dava "DLL load failed" e fechava).
try:
    import zxingcpp
    ZX_ERRO = None
except Exception as _e:
    zxingcpp = None
    ZX_ERRO = str(_e) or "falha ao carregar"

try:
    import win32print
    import win32ui
    from PIL import ImageWin
    WIN = True
except ImportError:
    WIN = False

VERSAO = "1.3.0"
# Endereco do version.json publicado (o Publicador de Atualizacoes mostra o endereco certo).
# Tambem pode ser definido sem editar o codigo: crie o arquivo atualizacao_url.txt na pasta de dados.
URL_ATUALIZACAO = "https://raw.githubusercontent.com/erick27-hash/app-etique/main/version.json"

LARGURA_MM, ALTURA_MM = 100, 150  # tamanho da etiqueta Shopee
DPMM = 8                          # 8 = 203 dpi (use 12 para impressora de 300 dpi)

DIAS = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado"]
HORA_FECHAMENTO = 17              # o total e atualizado todo dia as 17h
if getattr(sys, "frozen", False):  # versao instalada (.exe): os dados ficam em AppData
    PASTA = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "EtiquetasQR")
    os.makedirs(PASTA, exist_ok=True)
else:
    PASTA = os.path.dirname(os.path.abspath(__file__))
ARQ_CONTAGEM = os.path.join(PASTA, "contagem_etiquetas.json")
LOCK = threading.RLock()          # protege a contagem (tela do PC + celular mexem ao mesmo tempo)


def caminho_recurso(nome):
    """Arquivo que acompanha o programa (funciona no .py e dentro do .exe)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, nome)


# ---------------------------------------------------------------- contagem semanal
def segunda_de(dt):
    return (dt - timedelta(days=dt.weekday())).date().isoformat()


def estado_novo(dt, fechamento=None, fechamento_semana=None):
    return {"semana": segunda_de(dt), "dias": [0] * 6, "total": 0,
            "consolidado_em": dt.isoformat(timespec="seconds"),
            "fechamento_anterior": fechamento, "fechamento_semana": fechamento_semana,
            "aplicados": []}


def carregar():
    agora = datetime.now()
    try:
        with open(ARQ_CONTAGEM, "r", encoding="utf-8") as f:
            e = json.load(f)
        if len(e["dias"]) != 6:
            raise ValueError
        e.setdefault("fechamento_anterior", None)
        e.setdefault("fechamento_semana", None)   # semana a que o "fechamento_anterior" pertence
        e.setdefault("aplicados", [])             # ids de ajustes do celular ja somados (evita contar 2x)
        return e
    except Exception:
        return estado_novo(agora)


def salvar(e):
    """Grava em arquivo temporario e troca: se o PC desligar no meio, a contagem nao corrompe."""
    try:
        tmp = ARQ_CONTAGEM + ".tmp"
        with LOCK, open(tmp, "w", encoding="utf-8") as f:
            json.dump(e, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ARQ_CONTAGEM)
    except OSError:
        pass


def manutencao(e, agora=None):
    """Vira a semana na segunda (guarda o resultado final) e consolida o total as 17h.
    Roda a cada 5 s na tela e tambem antes de qualquer pedido do celular."""
    agora = agora or datetime.now()
    with LOCK:
        if e["semana"] != segunda_de(agora):
            novo = estado_novo(agora, fechamento=sum(e["dias"]), fechamento_semana=e["semana"])
            novo["aplicados"] = e.get("aplicados", [])
            e.clear()
            e.update(novo)
            salvar(e)
            return True
        marco = agora.replace(hour=HORA_FECHAMENTO, minute=0, second=0, microsecond=0)
        if agora < marco:
            marco -= timedelta(days=1)
        if datetime.fromisoformat(e["consolidado_em"]) < marco:
            e["total"] = sum(e["dias"])
            e["consolidado_em"] = agora.isoformat(timespec="seconds")
            salvar(e)
            return True
    return False


# ---------------------------------------------------------------- painel para o celular
PORTA = 8765
ARQ_CONFIG = os.path.join(PASTA, "config_celular.json")


def carregar_config():
    """Identificador e senha (token) deste PC, usados no pareamento com o app do celular."""
    try:
        with open(ARQ_CONFIG, "r", encoding="utf-8") as f:
            c = json.load(f)
        if c.get("id") and c.get("token"):
            return c
    except Exception:
        pass
    c = {"id": secrets.token_hex(4), "token": secrets.token_urlsafe(24)}
    try:
        with open(ARQ_CONFIG, "w", encoding="utf-8") as f:
            json.dump(c, f)
    except OSError:
        pass
    return c


CONFIG = carregar_config()


def montar_dados(e):
    with LOCK:
        manutencao(e)
        return {"dias": list(e["dias"]), "total": e["total"], "soma": sum(e["dias"]),
                "consolidado_em": datetime.fromisoformat(e["consolidado_em"]).strftime("%d/%m %H:%M"),
                "fechamento_anterior": e.get("fechamento_anterior"),
                "fechamento_semana": e.get("fechamento_semana"),
                "semana": e["semana"],
                "hoje": datetime.now().weekday()}


def ajustar(estado, delta):
    """+1 / -1 no dia de hoje, ja atualizando o total. Domingo nao conta."""
    wd = datetime.now().weekday()
    if wd > 5:
        return False
    with LOCK:
        manutencao(estado)
        estado["dias"][wd] = max(0, estado["dias"][wd] + delta)
        estado["total"] = sum(estado["dias"])
        estado["consolidado_em"] = datetime.now().isoformat(timespec="seconds")
        salvar(estado)
    return True


def aplicar_ops(estado, ops):
    """Soma os ajustes que o celular fez (inclusive os feitos com o PC fechado).
    Cada ajuste tem um id: se o celular reenviar (queda de rede), ele nao e contado 2x.
    Ajuste de dia (d) com delta (v) feito na semana (s)."""
    mudou = False
    with LOCK:
        manutencao(estado)
        aplicados = estado.setdefault("aplicados", [])
        vistos = set(aplicados)
        for op in ops[:5000]:
            try:
                oid, s = str(op["id"])[:64], str(op["s"])
                d, v = int(op["d"]), int(op["v"])
            except (KeyError, TypeError, ValueError):
                continue
            if oid in vistos or v == 0 or not 0 <= d <= 5 or abs(v) > 100000:
                continue
            vistos.add(oid)
            aplicados.append(oid)
            if s == estado["semana"]:
                estado["dias"][d] = max(0, estado["dias"][d] + v)
                mudou = True
            elif s == estado.get("fechamento_semana") and estado.get("fechamento_anterior") is not None:
                # ajuste feito na semana que o PC ja encerrou (PC ficou fechado na virada)
                estado["fechamento_anterior"] = max(0, estado["fechamento_anterior"] + v)
                mudou = True
        del aplicados[:-1000]
        if mudou:
            estado["total"] = sum(estado["dias"])
            estado["consolidado_em"] = datetime.now().isoformat(timespec="seconds")
        salvar(estado)
    return mudou


PAGINA = """<!doctype html>
<html lang="pt-br"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Contagem de etiquetas</title>
<style>
body{font-family:system-ui,sans-serif;margin:0;padding:16px;background:#0b0b0b;color:#f2f2f2}
h1{font-size:18px;margin:0 0 12px}
.total{background:#161616;border:1px solid #2e2e2e;border-radius:14px;padding:16px;margin-bottom:12px}
.total b{font-size:44px;display:block;color:#ff7a00}
.grade{display:grid;grid-template-columns:repeat(2,1fr);gap:8px}
.dia{background:#161616;border:2px solid #161616;border-radius:14px;padding:12px;text-align:center}
.dia.hoje{border-color:#ff7a00}
.dia span{display:block;font-size:13px;color:#8c8c8c}
.dia b{font-size:28px}
small{color:#8c8c8c;display:block;margin-top:10px}
</style></head><body>
<h1>Etiquetas da semana</h1>
<div class="total"><span>Total da semana</span><b id="total">-</b>
<small id="att"></small><small id="soma"></small><small id="fech"></small></div>
<div class="grade" id="grade"></div>
<small id="status">Conectando...</small>
<script>
const NOMES=["Segunda","Terça","Quarta","Quinta","Sexta","Sábado"];
async function carregar(){
  try{
    const d=await (await fetch("dados",{cache:"no-store"})).json();
    document.getElementById("total").textContent=d.total;
    document.getElementById("att").textContent="Atualizado em "+d.consolidado_em;
    document.getElementById("soma").textContent="Soma ao vivo dos dias: "+d.soma;
    document.getElementById("fech").textContent=d.fechamento_anterior===null?"":
      "Resultado final da semana anterior (sábado): "+d.fechamento_anterior;
    document.getElementById("grade").innerHTML=d.dias.map((n,i)=>
      '<div class="dia'+(i===d.hoje?' hoje':'')+'"><span>'+NOMES[i]+'</span><b>'+n+'</b></div>').join("");
    document.getElementById("status").textContent="Última checagem: "+new Date().toLocaleTimeString("pt-BR");
  }catch(e){document.getElementById("status").textContent="Sem conexão com o computador.";}
}
carregar();setInterval(carregar,5000);
</script></body></html>"""


def ip_local():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # nao envia nada; so descobre o IP da rede
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def iniciar_servidor(estado, sujo):
    """Serve a contagem para o celular na mesma rede Wi-Fi.
    / e /dados: painel web somente leitura. /ping e /api/*: app do celular (com token)."""
    class H(BaseHTTPRequestHandler):
        def _enviar(self, codigo, obj=None, corpo=None, tipo="application/json"):
            if obj is not None:
                corpo = json.dumps(obj).encode("utf-8")
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(corpo or b"")

        def _autorizado(self):
            return self.headers.get("Authorization", "") == "Bearer " + CONFIG["token"]

        def do_GET(self):
            if self.path.startswith("/ping"):
                self._enviar(200, {"app": "etiquetas", "id": CONFIG["id"]})
            elif self.path.startswith("/api/dados"):
                if not self._autorizado():
                    return self._enviar(401, {"erro": "nao autorizado"})
                self._enviar(200, montar_dados(estado))
            elif self.path.startswith("/dados"):
                self._enviar(200, montar_dados(estado))
            else:
                self._enviar(200, corpo=PAGINA.encode("utf-8"), tipo="text/html; charset=utf-8")

        def _corpo(self):
            n = min(int(self.headers.get("Content-Length", 0) or 0), 2_000_000)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_POST(self):
            rota = self.path.split("?")[0]
            if rota not in ("/api/ajuste", "/api/sync", "/api/atualizar"):
                return self._enviar(404, {"erro": "nao encontrado"})
            if not self._autorizado():
                return self._enviar(401, {"erro": "nao autorizado"})
            try:
                corpo = self._corpo()
                if rota == "/api/ajuste":      # app antigo: +1/-1 no dia de hoje
                    delta = 1 if corpo["delta"] > 0 else -1
                elif rota == "/api/sync":      # app novo: lista de ajustes (vale offline tambem)
                    ops = corpo.get("ops", [])
                    if not isinstance(ops, list):
                        raise ValueError
            except Exception:
                return self._enviar(400, {"erro": "pedido invalido"})
            if rota == "/api/ajuste":
                if not ajustar(estado, delta):
                    return self._enviar(409, {"erro": "domingo nao conta"})
                sujo["v"] = True
            elif rota == "/api/sync":
                if aplicar_ops(estado, ops):
                    sujo["v"] = True  # a tela do PC se redesenha no proximo tick
            else:                              # /api/atualizar: recalcula o total
                with LOCK:
                    manutencao(estado)
                    estado["total"] = sum(estado["dias"])
                    estado["consolidado_em"] = datetime.now().isoformat(timespec="seconds")
                    salvar(estado)
                sujo["v"] = True
            self._enviar(200, montar_dados(estado))

        def log_message(self, *a):
            pass

    try:
        srv = ThreadingHTTPServer(("0.0.0.0", PORTA), H)
    except OSError:
        return None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://{ip_local()}:{PORTA}"


def chave(nome):
    nome = nome.strip().upper().split(":")[-1]
    return nome if "." in nome else nome + ".GRF"


def separar(zpl):
    """Uma entrada por etiqueta, cada uma junto com as imagens (~DG) que ela usa."""
    imagens, etiquetas, fim = {}, [], 0
    for m in re.finditer(r"\^XA.*?\^XZ", zpl, flags=re.S | re.I):
        trecho = zpl[fim:m.start()] + m.group()
        fim = m.end()
        for g in re.finditer(r"~DG([^,~^]+),[^~^]*", trecho, flags=re.I):
            imagens[chave(g.group(1))] = g.group().strip()
        bloco = re.sub(r"~DG[^~^]*", "", m.group(), flags=re.I)
        # blocos sem conteudo (ex.: so ^ID, que apaga a imagem) nao sao etiquetas
        if not re.search(r"\^(FD|FV|SN|XG|IM|GF|GB|GC|GD|GE|GS)", bloco, re.I):
            continue
        usadas = [imagens[chave(n)] for n in re.findall(r"\^(?:XG|IM)([^,^~]+)", bloco, flags=re.I)
                  if chave(n) in imagens]
        etiquetas.append("\n".join(usadas + [bloco]))
    return etiquetas


def tem_qr(bloco, imagem):
    """QR criado por comando (^BQ) ou desenhado dentro da imagem da etiqueta."""
    if re.search(r"\^BQ", bloco, re.I):
        return True
    if zxingcpp is None:
        # Sem o leitor de imagem: na duvida imprime as etiquetas que usam imagem/grafico
        # (e onde o QR pode estar desenhado), em vez de deixar alguma etiqueta de fora.
        return bool(re.search(r"\^(?:XG|IM|GF)|~DG", bloco, re.I))
    return any(c.format == zxingcpp.BarcodeFormat.QRCode
               for c in zxingcpp.read_barcodes(imagem.convert("L")))


def renderizar(bloco):
    larg, alt = LARGURA_MM / 25.4, ALTURA_MM / 25.4
    url = f"https://api.labelary.com/v1/printers/{DPMM}dpmm/labels/{larg:.4f}x{alt:.4f}/0/"
    cab = {"Accept": "image/png", "Content-Type": "application/x-www-form-urlencoded"}
    for _ in range(5):
        r = requests.post(url, data=bloco.encode("utf-8"), headers=cab, timeout=30)
        if r.status_code == 429:
            time.sleep(1.5)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"O Labelary recusou a etiqueta ({r.status_code}): {r.text[:200]}")
        im = Image.open(io.BytesIO(r.content)).convert("L")
        return im.point(lambda p: 255 if p > 140 else 0).convert("1")
    raise RuntimeError("O servico de renderizacao esta ocupado. Tente de novo em instantes.")


def imprimir(nome, imagens):
    dc = win32ui.CreateDC()
    dc.CreatePrinterDC(nome)
    base = DPMM * 25.4
    sx, sy = dc.GetDeviceCaps(88) / base, dc.GetDeviceCaps(90) / base  # 88/90 = LOGPIXELSX/Y
    dc.StartDoc("Etiquetas QR")
    for im in imagens:
        w = im.width if abs(sx - 1) < 0.01 else round(im.width * sx)
        h = im.height if abs(sy - 1) < 0.01 else round(im.height * sy)
        dc.StartPage()
        ImageWin.Dib(im.convert("RGB")).draw(dc.GetHandleOutput(), (0, 0, w, h))
        dc.EndPage()
    dc.EndDoc()
    dc.DeleteDC()


# ---------------------------------------------------------------- atualizacao remota
def url_atualizacao():
    try:
        with open(os.path.join(PASTA, "atualizacao_url.txt"), "r", encoding="utf-8") as f:
            u = f.read().strip()
        if u:
            return u
    except OSError:
        pass
    return URL_ATUALIZACAO.strip()


def versao_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v)))[:4]


def checar_atualizacao():
    """Retorna (status, dados). status: nova | atual | sem_url | erro."""
    url = url_atualizacao()
    if not url:
        return "sem_url", None
    try:
        r = requests.get(url, timeout=8, headers={"Cache-Control": "no-cache"})
        r.raise_for_status()
        d = r.json()
        return ("nova" if versao_tuple(d["versao"]) > versao_tuple(VERSAO) else "atual"), d
    except Exception:
        return "erro", None


def _baixar(base, relativo, sha):
    r = requests.get(urljoin(base, relativo), timeout=120)
    r.raise_for_status()
    dados = r.content
    if sha and hashlib.sha256(dados).hexdigest().lower() != sha.lower():
        raise RuntimeError("O arquivo baixado esta corrompido (a verificacao falhou). Tente de novo.")
    return dados


def baixar_atualizacao(d):
    """Baixa e confere a nova versao. Retorna o caminho do .exe novo (versao instalada) ou None."""
    base = url_atualizacao()
    if getattr(sys, "frozen", False):
        if not d.get("exe"):
            raise RuntimeError("Esta atualizacao nao inclui a versao instalada (.exe).")
        dados = _baixar(base, d["exe"], d.get("exe_sha256"))
        novo = os.path.join(PASTA, "EtiquetasQR_novo.exe")
        with open(novo, "wb") as f:
            f.write(dados)
        return novo
    if not d.get("arquivo"):
        raise RuntimeError("Esta atualizacao nao inclui o arquivo do programa.")
    dados = _baixar(base, d["arquivo"], d.get("sha256"))
    compile(dados.decode("utf-8"), "etiquetas_qr.py", "exec")  # nao instala arquivo quebrado
    alvo = os.path.abspath(__file__)
    shutil.copy2(alvo, alvo + ".bak")
    with open(alvo + ".novo", "wb") as f:
        f.write(dados)
    os.replace(alvo + ".novo", alvo)
    return None


def instalar_vcredist():
    """Baixa e instala o Visual C++ Redistributable (o Windows pede permissao de administrador).
    E ele que falta quando aparece 'DLL load failed while importing zxingcpp'."""
    arq = "vc_redist.x64.exe" if struct.calcsize("P") * 8 == 64 else "vc_redist.x86.exe"
    r = requests.get(f"https://aka.ms/vs/17/release/{arq}", timeout=180)
    r.raise_for_status()
    destino = os.path.join(tempfile.gettempdir(), arq)
    with open(destino, "wb") as f:
        f.write(r.content)
    import ctypes
    ok = ctypes.windll.shell32.ShellExecuteW(None, "runas", destino, "/install /passive /norestart",
                                             None, 1)
    if ok <= 32:
        raise RuntimeError("A instalacao foi cancelada (e preciso permitir como administrador).")


def agendar_reinicio(trocar=None):
    """Cria um .bat que espera este programa fechar, troca o .exe (se preciso) e abre de novo."""
    if getattr(sys, "frozen", False):
        abrir = f'start "" "{sys.executable}"'
    else:
        abrir = f'start "" "{sys.executable}" "{os.path.abspath(__file__)}"'
    bat = os.path.join(PASTA, "reiniciar.bat")
    linhas = ["@echo off", "chcp 65001 >nul", "set n=0", ":t", "set /a n+=1"]
    if trocar:
        linhas += [f'move /y "{trocar}" "{sys.executable}" >nul 2>&1 && goto ok',
                   "if %n% geq 30 goto fim", "ping -n 2 127.0.0.1 >nul", "goto t", ":ok"]
    else:
        linhas += ["ping -n 3 127.0.0.1 >nul"]
    linhas += [abrir, ":fim", 'del "%~f0"']
    with open(bat, "w", encoding="utf-8", newline="\r\n") as f:
        f.write("\n".join(linhas) + "\n")
    subprocess.Popen(["cmd", "/c", bat], creationflags=0x08000000, close_fds=True)


# ---------------------------------------------------------------- visual (preto e laranja)
FUNDO, CARD, CARD2, BORDA = "#0B0B0B", "#161616", "#232323", "#2E2E2E"
LARANJA, LARANJA_ESC = "#FF7A00", "#D96600"
TEXTO, CINZA = "#F2F2F2", "#8C8C8C"
FONTE = "Segoe UI"


def cor_total(n):  # mesma escala de cores do app do celular
    return "#B266FF" if n > 100 else "#43A047" if n == 100 else "#FBC02D" if n >= 50 else "#E53935"


def retangulo_arredondado(cv, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, **kw)


def botao(pai, texto, comando, primario=False, pequeno=False):
    bg, fg = (LARANJA, "#111111") if primario else (CARD2, TEXTO)
    hover = LARANJA_ESC if primario else BORDA
    b = tk.Button(pai, text=texto, command=comando, bg=bg, fg=fg, activebackground=hover,
                  activeforeground=fg, relief="flat", bd=0, cursor="hand2",
                  font=(FONTE, 9 if pequeno else 10, "bold"),
                  padx=10 if pequeno else 18, pady=3 if pequeno else 9)
    b.bind("<Enter>", lambda e: b.config(bg=hover))
    b.bind("<Leave>", lambda e: b.config(bg=bg))
    return b


def cartao(pai):
    return tk.Frame(pai, bg=CARD, highlightbackground=BORDA, highlightthickness=1)


def rotulo(pai, texto, **kw):
    kw.setdefault("bg", pai.cget("bg"))
    kw.setdefault("fg", TEXTO)
    kw.setdefault("font", (FONTE, 10))
    return tk.Label(pai, text=texto, **kw)


def main():
    try:  # texto nitido em telas de alta resolucao
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:  # barra de tarefas: usa o icone do programa (e nao o do Python)
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("EtiquetasQR.Contagem")
    except Exception:
        pass
    root = tk.Tk()
    root.title("Etiquetas QR")
    root.geometry("980x800")
    root.minsize(880, 700)
    root.configure(bg=FUNDO)
    ico = caminho_recurso("icone.ico")
    try:
        root.iconbitmap(default=ico)  # janela, barra de tarefas e Alt+Tab
    except Exception:
        try:
            root.iconbitmap(ico)
        except Exception:
            pass
    fotos = {}  # guarda as imagens (o Tk apaga a imagem se ninguem a referencia)
    try:
        from PIL import ImageTk
        im_ico = Image.open(ico)
        try:
            im_ico.size = max(im_ico.info.get("sizes") or [im_ico.size])  # maior tamanho do .ico
        except Exception:
            pass
        fotos["logo"] = ImageTk.PhotoImage(im_ico.convert("RGBA").resize((48, 48), Image.LANCZOS))
        fotos["janela"] = ImageTk.PhotoImage(im_ico.convert("RGBA").resize((64, 64), Image.LANCZOS))
        try:
            root.iconphoto(True, fotos["janela"])
        except Exception:
            pass
    except Exception:
        pass

    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure("TCombobox", fieldbackground=CARD2, background=CARD2, foreground=TEXTO,
                 arrowcolor=LARANJA, bordercolor=BORDA, lightcolor=CARD2, darkcolor=CARD2,
                 selectbackground=CARD2, selectforeground=TEXTO, padding=6)
    st.map("TCombobox", fieldbackground=[("readonly", CARD2)], foreground=[("readonly", TEXTO)])
    root.option_add("*TCombobox*Listbox.background", CARD2)
    root.option_add("*TCombobox*Listbox.foreground", TEXTO)
    root.option_add("*TCombobox*Listbox.selectBackground", LARANJA)
    root.option_add("*TCombobox*Listbox.selectForeground", "#111111")

    info = tk.StringVar(value="Cole o código ZPL abaixo (Ctrl+V) ou abra um arquivo.")
    so_qr = tk.BooleanVar(value=True)
    impr = tk.StringVar()
    estado = carregar()
    editando = {"on": False}
    sujo = {"v": False}
    upd = {"d": None, "manual": False, "checou": None, "ok": False, "trocar": None, "erro": None}

    # ------------------------------------------------------------ cabecalho
    cab = tk.Frame(root, bg=FUNDO)
    cab.pack(fill="x", padx=22, pady=(18, 8))
    if "logo" in fotos:
        logo = tk.Label(cab, image=fotos["logo"], bg=FUNDO, bd=0)
    else:
        logo = tk.Canvas(cab, width=48, height=48, bg=FUNDO, highlightthickness=0)
        retangulo_arredondado(logo, 2, 2, 46, 46, 12, fill=LARANJA, outline="")
        logo.create_text(24, 24, text="QR", fill="#111111", font=(FONTE, 15, "bold"))
    logo.pack(side="left")
    tit = tk.Frame(cab, bg=FUNDO)
    tit.pack(side="left", padx=12)
    rotulo(tit, "Etiquetas QR", font=(FONTE, 19, "bold")).pack(anchor="w")
    rotulo(tit, "Impressão em lote e contagem semanal", fg=CINZA, font=(FONTE, 9)).pack(anchor="w")
    lado = tk.Frame(cab, bg=FUNDO)
    lado.pack(side="right")
    botao(lado, "📱  Parear celular", lambda: mostrar_qr(), primario=True).pack(side="right")
    lbl_cel = rotulo(lado, "", fg=CINZA, font=(FONTE, 9))
    lbl_cel.pack(side="right", padx=14)

    # faixa de atualizacao (aparece so quando existe versao nova)
    faixa = tk.Frame(root, bg=LARANJA)
    lbl_faixa = tk.Label(faixa, bg=LARANJA, fg="#111111", font=(FONTE, 10, "bold"))
    lbl_faixa.pack(side="left", padx=16, pady=8)
    btn_faixa = tk.Button(faixa, text="Atualizar agora", bg="#111111", fg=LARANJA, relief="flat", bd=0,
                          font=(FONTE, 10, "bold"), padx=14, pady=4, cursor="hand2",
                          activebackground="#000000", activeforeground=LARANJA,
                          command=lambda: instalar_update())
    btn_faixa.pack(side="right", padx=12, pady=6)

    # aviso: leitor de QR em imagem indisponivel (falta componente do Windows)
    faixa_zx = tk.Frame(root, bg="#E53935")
    tk.Label(faixa_zx, bg="#E53935", fg="#FFFFFF", font=(FONTE, 10, "bold"), justify="left",
             text="O leitor de QR em imagem não carregou (falta um componente do Windows).\n"
                  "Na dúvida, o programa imprime também as etiquetas com imagem.").pack(side="left", padx=16, pady=8)
    btn_zx = tk.Button(faixa_zx, text="Corrigir agora", bg="#111111", fg="#FFFFFF", relief="flat", bd=0,
                       font=(FONTE, 10, "bold"), padx=14, pady=4, cursor="hand2",
                       activebackground="#000000", activeforeground="#FFFFFF",
                       command=lambda: corrigir_zx())
    btn_zx.pack(side="right", padx=12, pady=6)
    if zxingcpp is None:
        faixa_zx.pack(fill="x", padx=22, pady=(0, 6), after=cab)
    fix = {"fim": False, "erro": None}

    # ------------------------------------------------------------ cartao: contagem
    c1 = cartao(root)
    c1.pack(fill="x", padx=22, pady=(6, 10))
    t1 = tk.Frame(c1, bg=CARD)
    t1.pack(fill="x", padx=20, pady=(14, 0))
    rotulo(t1, "CONTAGEM DA SEMANA", fg=LARANJA, font=(FONTE, 9, "bold")).pack(side="left")
    lbl_att = rotulo(t1, "", fg=CINZA, font=(FONTE, 9))
    lbl_att.pack(side="right")

    meio = tk.Frame(c1, bg=CARD)
    meio.pack(fill="x", padx=20, pady=(2, 6))
    esq = tk.Frame(meio, bg=CARD)
    esq.pack(side="left", padx=(0, 26))
    lbl_total = rotulo(esq, "0", fg=LARANJA, font=(FONTE, 58, "bold"))
    lbl_total.pack(anchor="w")
    rotulo(esq, "etiquetas na semana", fg=CINZA, font=(FONTE, 10)).pack(anchor="w", pady=(0, 4))

    grade = tk.Frame(meio, bg=CARD)
    grade.pack(side="left", fill="x", expand=True)
    tiles, lbl_qtd, frm_edit = [], [], []
    for i, nome in enumerate(DIAS):
        grade.columnconfigure(i, weight=1, uniform="d")
        tl = tk.Frame(grade, bg=CARD2, highlightthickness=2, highlightbackground=CARD2)
        tl.grid(row=0, column=i, padx=4, sticky="nsew")
        rotulo(tl, nome[:3].upper(), fg=CINZA, font=(FONTE, 9, "bold")).pack(pady=(8, 0))
        lq = rotulo(tl, "0", font=(FONTE, 22, "bold"))
        lq.pack()
        fr = tk.Frame(tl, bg=CARD2)
        botao(fr, "−", lambda i=i: mudar(i, -1), pequeno=True).pack(side="left", padx=2)
        botao(fr, "+", lambda i=i: mudar(i, +1), pequeno=True).pack(side="left", padx=2)
        fr.pack(pady=(0, 8))
        fr.pack_forget()  # so aparece em "Editar contagem"
        tiles.append(tl)
        lbl_qtd.append(lq)
        frm_edit.append(fr)

    rodape1 = tk.Frame(c1, bg=CARD)
    rodape1.pack(fill="x", padx=20, pady=(4, 14))
    tx = tk.Frame(rodape1, bg=CARD)
    tx.pack(side="left")
    lbl_parcial = rotulo(tx, "", fg=CINZA, font=(FONTE, 9))
    lbl_parcial.pack(anchor="w")
    lbl_fech = rotulo(tx, "", fg=CINZA, font=(FONTE, 9))
    lbl_fech.pack(anchor="w")
    btn_editar = botao(rodape1, "Editar contagem", lambda: alternar_edicao())
    btn_editar.pack(side="right")
    botao(rodape1, "Atualizar total agora", lambda: consolidar()).pack(side="right", padx=8)

    # ------------------------------------------------------------ cartao: impressao
    c2 = cartao(root)
    c2.pack(fill="both", expand=True, padx=22, pady=(0, 10))
    t2 = tk.Frame(c2, bg=CARD)
    t2.pack(fill="x", padx=20, pady=(14, 8))
    rotulo(t2, "IMPRESSÃO EM LOTE", fg=LARANJA, font=(FONTE, 9, "bold")).pack(side="left")
    rotulo(t2, "", textvariable=info, fg=CINZA, font=(FONTE, 9)).pack(side="right")

    ferr = tk.Frame(c2, bg=CARD)
    ferr.pack(fill="x", padx=20, pady=(0, 8))
    txt = tk.Text(c2, wrap="none", font=("Consolas", 9), bg="#0F0F0F", fg=TEXTO,
                  insertbackground=LARANJA, relief="flat", selectbackground=LARANJA,
                  selectforeground="#111111", highlightthickness=1, highlightbackground=BORDA,
                  highlightcolor=LARANJA, padx=10, pady=8)
    txt.pack(fill="both", expand=True, padx=20)
    base = tk.Frame(c2, bg=CARD)
    base.pack(fill="x", padx=20, pady=(10, 16))

    # ------------------------------------------------------------ rodape
    rod = tk.Frame(root, bg=FUNDO)
    rod.pack(fill="x", padx=22, pady=(0, 12))
    rotulo(rod, f"Versão {VERSAO}", fg=CINZA, font=(FONTE, 9)).pack(side="left")
    lnk = rotulo(rod, "Buscar atualização", fg=LARANJA, font=(FONTE, 9, "underline"), cursor="hand2")
    lnk.pack(side="right")
    lnk.bind("<Button-1>", lambda e: buscar_update(True))

    # ------------------------------------------------------------ servidor do celular
    url = iniciar_servidor(estado, sujo)
    if url:
        lbl_cel.config(text="● Celular liberado nesta rede Wi-Fi", fg="#43A047")
    else:
        lbl_cel.config(text="● Celular indisponível (porta ocupada)", fg="#E53935")

    def soma():
        return sum(estado["dias"])

    def redesenhar():
        hoje = datetime.now().weekday()
        for i in range(6):
            lbl_qtd[i].config(text=str(estado["dias"][i]))
            tiles[i].config(highlightbackground=LARANJA if i == hoje else CARD2)
        em = datetime.fromisoformat(estado["consolidado_em"]).strftime("%d/%m %H:%M")
        lbl_total.config(text=str(estado["total"]), fg=cor_total(estado["total"]))
        lbl_att.config(text=f"Atualizado em {em}  ·  o total atualiza todo dia às {HORA_FECHAMENTO}h")
        lbl_parcial.config(text=f"Soma ao vivo dos dias: {soma()}")
        fa = estado.get("fechamento_anterior")
        lbl_fech.config(text="" if fa is None else f"Resultado final da semana anterior (sábado): {fa}")

    def consolidar():
        with LOCK:
            estado["total"] = soma()
            estado["consolidado_em"] = datetime.now().isoformat(timespec="seconds")
            salvar(estado)
        redesenhar()

    def mudar(i, delta):
        with LOCK:
            estado["dias"][i] = max(0, estado["dias"][i] + delta)
            salvar(estado)
        redesenhar()

    def corrigir_zx():
        btn_zx.config(text="Instalando...", state="disabled")

        def trabalho():
            try:
                instalar_vcredist()
            except Exception as e:
                fix["erro"] = str(e)
            fix["fim"] = True
        threading.Thread(target=trabalho, daemon=True).start()

    def alternar_edicao():
        editando["on"] = not editando["on"]
        for fr in frm_edit:
            if editando["on"]:
                fr.pack(pady=(0, 8))
            else:
                fr.pack_forget()
        if editando["on"]:
            btn_editar.config(text="Concluir edição")
        else:
            btn_editar.config(text="Editar contagem")
            consolidar()  # ao concluir, o total reflete os ajustes

    def mostrar_qr():
        """Mostra o QR que o app do celular le uma unica vez para parear."""
        try:
            import qrcode
            from PIL import ImageTk
        except ImportError:
            messagebox.showerror("Falta instalar", "Abra o terminal e rode:\n\npip install qrcode[pil]")
            return
        carga = json.dumps({"a": "etiquetas", "h": ip_local(), "p": PORTA,
                            "i": CONFIG["id"], "t": CONFIG["token"]})
        qr = qrcode.QRCode(box_size=8, border=2)
        qr.add_data(carga)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        w = tk.Toplevel(root)
        w.title("Parear celular")
        w.configure(bg=CARD)
        w.resizable(False, False)
        rotulo(w, "Parear celular", font=(FONTE, 16, "bold")).pack(padx=30, pady=(22, 2))
        rotulo(w, "Só precisa fazer isso uma vez", fg=CINZA, font=(FONTE, 9)).pack()
        foto = ImageTk.PhotoImage(img)
        moldura = tk.Frame(w, bg="white", padx=10, pady=10)
        moldura.pack(padx=30, pady=16)
        lb = tk.Label(moldura, image=foto, bg="white")
        lb.image = foto
        lb.pack()
        rotulo(w, "1. Abra o app no celular\n2. Aponte a câmera para este QR\n3. Pronto: a contagem aparece sozinha",
               justify="left", fg=TEXTO).pack(padx=30)
        rotulo(w, "Quem ler este QR consegue ajustar a contagem. Não compartilhe.",
               fg=CINZA, font=(FONTE, 8)).pack(padx=30, pady=(12, 22))

    def contar(n):
        """Soma n etiquetas ao dia de hoje (domingo nao conta)."""
        wd = datetime.now().weekday()
        if n > 0 and wd < 6:
            with LOCK:
                manutencao(estado)
                estado["dias"][wd] += n
                salvar(estado)
            redesenhar()

    def verificar():
        """Roda a cada 5 s: atualiza a tela, zera a semana na segunda e atualiza o total as 17h."""
        manutencao(estado)
        redesenhar()
        root.after(5000, verificar)

    # ------------------------------------------------------------ atualizacao remota
    def buscar_update(manual=False):
        def trabalho():
            upd["manual"] = manual
            upd["checou"] = checar_atualizacao()
        threading.Thread(target=trabalho, daemon=True).start()

    def buscar_periodico():
        buscar_update(False)
        root.after(4 * 3600 * 1000, buscar_periodico)

    def instalar_update():
        d = upd["d"]
        if not d:
            return
        btn_faixa.config(text="Baixando...", state="disabled")

        def trabalho():
            try:
                upd["trocar"] = baixar_atualizacao(d)
                upd["ok"] = True
            except Exception as e:
                upd["erro"] = str(e)
        threading.Thread(target=trabalho, daemon=True).start()

    def tratar_update():
        if upd["checou"]:
            status, d = upd["checou"]
            upd["checou"] = None
            if status == "nova":
                upd["d"] = d
                extra = f" — {d['novidades']}" if d.get("novidades") else ""
                lbl_faixa.config(text=f"Nova versão {d['versao']} disponível{extra}")
                faixa.pack(fill="x", padx=22, pady=(0, 6), after=cab)
            elif upd["manual"]:
                msg = {"atual": "Você já está na versão mais recente.",
                       "sem_url": "A atualização remota ainda não foi configurada neste computador.",
                       "erro": "Não consegui verificar agora. Confira a internet e tente de novo."}[status]
                messagebox.showinfo("Atualização", msg)
        if upd["erro"]:
            e, upd["erro"] = upd["erro"], None
            btn_faixa.config(text="Atualizar agora", state="normal")
            messagebox.showerror("Não foi possível atualizar", e)
        if upd["ok"]:
            upd["ok"] = False
            messagebox.showinfo("Atualização pronta", "O programa vai fechar e abrir de novo sozinho.")
            agendar_reinicio(upd["trocar"])
            root.destroy()
            return True
        return False

    # ------------------------------------------------------------ impressao
    def selecionadas():
        return separar(txt.get("1.0", "end"))

    def atualizar():
        info.set(f"{len(selecionadas())} etiquetas no código"
                 + ("  ·  só as com QR code serão impressas" if so_qr.get() else ""))

    def abrir():
        f = filedialog.askopenfilename(filetypes=[("ZPL / texto", "*.zpl *.txt *.prn"), ("Todos", "*.*")])
        if f:
            with open(f, "r", encoding="utf-8", errors="ignore") as fh:
                txt.delete("1.0", "end")
                txt.insert("1.0", fh.read())

    def gerar():
        sel = selecionadas()
        if not sel:
            messagebox.showwarning("Nada para imprimir",
                                   "Nenhuma etiqueta encontrada no codigo.")
            return []
        imagens = []
        for i, b in enumerate(sel, 1):
            info.set(f"Gerando etiqueta {i} de {len(sel)}...")
            root.update()
            im = renderizar(b)
            if not so_qr.get() or tem_qr(b, im):
                imagens.append(im)
            time.sleep(0.4)
        if not imagens:
            messagebox.showwarning("Nada para imprimir",
                                   "Nenhum QR code encontrado. Desmarque 'So etiquetas com QR code' "
                                   "para imprimir todas.")
        return imagens

    def imprimir_tudo():
        try:
            imagens = gerar()
            if imagens:
                info.set("Enviando para a impressora...")
                root.update()
                imprimir(impr.get(), imagens)
                contar(len(imagens))
                messagebox.showinfo("Pronto", f"{len(imagens)} etiquetas enviadas para a impressora.")
        except Exception as e:
            messagebox.showerror("Erro", str(e))
        atualizar()

    def salvar_pdf():
        caminho = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")])
        if not caminho:
            return
        try:
            imagens = gerar()
            if imagens:
                imagens[0].save(caminho, "PDF", resolution=DPMM * 25.4, save_all=True,
                                append_images=imagens[1:])
                contar(len(imagens))
                messagebox.showinfo("Pronto", "PDF salvo. Imprima em 'Tamanho real' (100%).")
        except Exception as e:
            messagebox.showerror("Erro", str(e))
        atualizar()

    botao(ferr, "Abrir arquivo ZPL", abrir, pequeno=True).pack(side="left")
    botao(ferr, "Limpar", lambda: txt.delete("1.0", "end"), pequeno=True).pack(side="left", padx=8)
    tk.Checkbutton(ferr, text="Só etiquetas com QR code", variable=so_qr, command=atualizar,
                   bg=CARD, fg=TEXTO, selectcolor=CARD2, activebackground=CARD, activeforeground=TEXTO,
                   font=(FONTE, 10), bd=0, highlightthickness=0, cursor="hand2").pack(side="left", padx=14)

    botao(base, "Imprimir tudo", imprimir_tudo, primario=True).pack(side="right") if WIN else None
    botao(base, "Salvar PDF", salvar_pdf).pack(side="right", padx=(0, 8) if WIN else 0)
    if WIN:
        nomes = [p[2] for p in win32print.EnumPrinters(2 | 4)]
        try:
            padrao = win32print.GetDefaultPrinter()
        except Exception:
            padrao = nomes[0] if nomes else ""
        impr.set(next((n for n in nomes if re.search(r"mdk|tomate", n, re.I)), padrao))
        rotulo(base, "Impressora", fg=CINZA, font=(FONTE, 9)).pack(side="left")
        ttk.Combobox(base, textvariable=impr, values=nomes, width=38, state="readonly").pack(side="left", padx=10)

    estado_txt = {"n": -1}

    def tick():
        if sujo["v"]:  # o celular mexeu na contagem
            sujo["v"] = False
            redesenhar()
        if fix["fim"]:
            fix["fim"] = False
            btn_zx.config(text="Corrigir agora", state="normal")
            if fix["erro"]:
                e, fix["erro"] = fix["erro"], None
                messagebox.showerror("Não foi possível instalar", e)
            else:
                messagebox.showinfo("Quase lá", "Depois que a instalação do Windows terminar, "
                                                "feche e abra o programa de novo.")
        if tratar_update():
            return
        n = len(txt.get("1.0", "end"))
        if n != estado_txt["n"]:
            estado_txt["n"] = n
            atualizar()
        root.after(700, tick)

    tick()
    verificar()
    root.after(3000, buscar_periodico)
    root.mainloop()


if __name__ == "__main__":
    main()
