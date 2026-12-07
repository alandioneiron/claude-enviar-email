#!/usr/bin/env python3
"""Envio de e-mail com anexos pela conta do próprio usuário (skill enviar-email do Claude).

Só usa a biblioteca padrão do Python (3.8+), em Windows e macOS.

    python enviar_email.py status                    situação da configuração (sem segredos)
    python enviar_email.py configurar                abre a janela de configuração
    python enviar_email.py testar                    testa o login no servidor, sem enviar nada
    python enviar_email.py enviar MENSAGEM.json [--simular]
    python enviar_email.py contatos [BUSCA] [--importar ARQ] [--nomear EMAIL NOME]

Cada envio guarda os destinatários em contatos.json (agenda local). Em "para", "cc" e "cco"
pode-se usar o nome ou parte do e-mail de um contato ("Bruno Bastos", "pedroneto") em vez do endereço.

Dados da empresa (nome, rodapé da assinatura, servidor de e-mail) vêm, nesta ordem, de:
  1. o que o usuário salvou na janela;
  2. o arquivo empresa.json na pasta da skill (perfil distribuído para a equipe, opcional);
  3. detecção pelo domínio do e-mail (Gmail, Microsoft 365/Outlook, Yahoo, UOL ou mail.<domínio>).

A senha nunca é gravada em texto puro: no Windows ela é cifrada com DPAPI
(só o usuário do Windows que a cadastrou consegue decifrar); no macOS vai para o Keychain.
"""
import argparse
import datetime
import imaplib
import json
import mimetypes
import os
import re
import shutil
import smtplib
import ssl
import subprocess
import sys
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr

LIMITE_ANEXOS_MB = 20
APP = "claude-enviar-email"
PERFIL_EMPRESA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "empresa.json")
CAMPOS_SERVIDOR = ("smtp", "porta_smtp", "imap", "porta_imap")


def perfil_empresa():
    """empresa.json na pasta da skill: perfil que quem distribui a skill pode deixar pronto."""
    if not os.path.isfile(PERFIL_EMPRESA):
        return {}
    with open(PERFIL_EMPRESA, encoding="utf-8-sig") as f:
        return json.load(f)


# pasta de configuração de uma versão anterior da skill, migrada automaticamente se o perfil indicar
APP_ANTIGO = perfil_empresa().get("pasta_config_antiga") or None

# ---------------------------------------------------------------- caminhos
def _base_config():
    if sys.platform == "win32":
        return os.environ.get("APPDATA") or os.path.expanduser("~")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support")
    return os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")


def pasta_config():
    p = os.path.join(_base_config(), APP)
    antiga = os.path.join(_base_config(), APP_ANTIGO) if APP_ANTIGO else None
    if antiga and not os.path.isdir(p) and os.path.isfile(os.path.join(antiga, "config.json")):
        shutil.copytree(antiga, p)  # migra a configuração da versão anterior
        cfg_p = os.path.join(p, "config.json")
        with open(cfg_p, encoding="utf-8") as f:
            cfg = json.load(f)
        img = cfg.get("assinatura_imagem")
        if img and os.path.dirname(os.path.abspath(img)) == os.path.abspath(antiga):
            cfg["assinatura_imagem"] = os.path.join(p, os.path.basename(img))
            with open(cfg_p, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.makedirs(p, exist_ok=True)
    return p

CONFIG = os.path.join(pasta_config(), "config.json")
SENHA_WIN = os.path.join(pasta_config(), "senha.dpapi")
LOG = os.path.join(pasta_config(), "envios.log")
CONTATOS = os.path.join(pasta_config(), "contatos.json")

# ---------------------------------------------------------------- senha
if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def _dpapi(dados, proteger):
        crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
        buf = ctypes.create_string_buffer(dados, len(dados))
        entrada = _BLOB(len(dados), buf)
        saida = _BLOB()
        if proteger:
            ok = crypt32.CryptProtectData(ctypes.byref(entrada), APP, None, None, None, 0, ctypes.byref(saida))
        else:
            ok = crypt32.CryptUnprotectData(ctypes.byref(entrada), None, None, None, None, 0, ctypes.byref(saida))
        if not ok:
            raise OSError("Falha no DPAPI do Windows (código %d)" % ctypes.GetLastError())
        try:
            return ctypes.string_at(saida.pbData, saida.cbData)
        finally:
            kernel32.LocalFree(saida.pbData)


def salvar_senha(email, senha):
    if sys.platform == "win32":
        with open(SENHA_WIN, "wb") as f:
            f.write(_dpapi(senha.encode("utf-8"), True))
    elif sys.platform == "darwin":
        subprocess.run(["security", "add-generic-password", "-U", "-s", APP, "-a", email, "-w", senha],
                       check=True, capture_output=True)
    else:
        raise SystemExit("Sistema não suportado para guardar a senha (só Windows e macOS).")


def ler_senha(email):
    if sys.platform == "win32":
        if not os.path.exists(SENHA_WIN):
            return None
        with open(SENHA_WIN, "rb") as f:
            return _dpapi(f.read(), False).decode("utf-8")
    if sys.platform == "darwin":
        for servico in filter(None, (APP, APP_ANTIGO)):
            r = subprocess.run(["security", "find-generic-password", "-s", servico, "-a", email, "-w"],
                               capture_output=True, text=True)
            if r.returncode == 0:
                return r.stdout.rstrip("\n")
    return None

# ---------------------------------------------------------------- config e empresa
def ler_config():
    if not os.path.exists(CONFIG):
        return None
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def gravar_config(cfg):
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def _mx(dominio):
    """Servidores MX do domínio via nslookup (existe no Windows e no macOS)."""
    try:
        r = subprocess.run(["nslookup", "-type=mx", dominio], capture_output=True, text=True, timeout=10)
        return [x.lower().rstrip(".") for x in re.findall(r"mail exchanger = (?:\d+ )?(\S+)", r.stdout)]
    except (OSError, subprocess.SubprocessError):
        return []


PROVEDORES = [
    # (padrão no domínio ou no MX, servidores, observação)
    (r"(^|\.)(gmail\.com|googlemail\.com|google\.com)$",
     {"smtp": "smtp.gmail.com", "porta_smtp": 587, "imap": "imap.gmail.com", "porta_imap": 993},
     "Google: use uma senha de app (myaccount.google.com/apppasswords), não a senha normal."),
    (r"(^|\.)(outlook\.com|hotmail\.com|live\.com|office365\.com)$",
     {"smtp": "smtp.office365.com", "porta_smtp": 587, "imap": "outlook.office365.com", "porta_imap": 993},
     "Microsoft: o administrador precisa ter liberado SMTP AUTH para a conta."),
    (r"(^|\.)(yahoo\.com|yahoo\.com\.br|yahoodns\.net)$",
     {"smtp": "smtp.mail.yahoo.com", "porta_smtp": 587, "imap": "imap.mail.yahoo.com", "porta_imap": 993},
     "Yahoo: use uma senha de app."),
    (r"(^|\.)uol\.com\.br$",
     {"smtp": "smtps.uol.com.br", "porta_smtp": 587, "imap": "imap.uol.com.br", "porta_imap": 993}, ""),
]


def detectar_servidor(email):
    """Sugere servidores SMTP/IMAP pelo domínio do e-mail. Retorna (dict, observação)."""
    dominio = email.rsplit("@", 1)[-1].lower().strip()
    if not dominio or "." not in dominio:
        return {}, ""
    candidatos = [dominio] + _mx(dominio)
    for padrao, servidores, obs in PROVEDORES:
        if any(re.search(padrao, c) for c in candidatos):
            return dict(servidores), obs
    return ({"smtp": "mail." + dominio, "porta_smtp": 587, "imap": "mail." + dominio, "porta_imap": 993},
            "Servidor próprio: confirme o endereço com quem administra o e-mail.")


def empresa(cfg):
    """Dados efetivos da empresa/servidor: janela > empresa.json > detecção pelo domínio."""
    cfg = cfg or {}
    e = {"nome": "", "nome_curto": "", "rodape": []}
    e.update({k: v for k, v in perfil_empresa().items() if v not in (None, "")})
    e.update({k: v for k, v in (cfg.get("empresa") or {}).items() if v not in (None, "")})
    if not e.get("smtp") and cfg.get("email"):  # detecção (nslookup) só quando nada definiu o servidor
        e.update({k: v for k, v in detectar_servidor_cache(cfg["email"]).items() if not e.get(k)})
    return e


_cache_det = {}


def detectar_servidor_cache(email):
    if email not in _cache_det:
        _cache_det[email] = detectar_servidor(email)[0]
    return _cache_det[email]


def configurado():
    cfg = ler_config()
    return bool(cfg and cfg.get("email") and empresa(cfg).get("smtp") and ler_senha(cfg["email"]))


def nome_remetente(cfg):
    curto = empresa(cfg).get("nome_curto")
    nome = cfg.get("nome") or ""
    return "%s - %s" % (nome, curto) if nome and curto else nome


def assinatura(cfg):
    if cfg.get("usar_texto_assinatura") is False:
        return []
    if cfg.get("assinatura_personalizada"):
        return cfg["assinatura_personalizada"]
    return assinatura_padrao(cfg)


def imagem_assinatura(cfg):
    p = cfg.get("assinatura_imagem")
    return p if p and os.path.isfile(p) else None


def assinatura_padrao(cfg, emp=None):
    emp = emp if emp is not None else empresa(cfg)
    linhas = [cfg.get("nome", ""), cfg.get("cargo", ""), emp.get("nome", ""), cfg.get("telefone", "")]
    linhas += list(emp.get("rodape") or [])
    return [l for l in linhas if l]

# ---------------------------------------------------------------- servidor
def _conectar(emp, timeout):
    host, porta = emp["smtp"], int(emp.get("porta_smtp") or 587)
    ctx = ssl.create_default_context()
    if porta == 465:
        return smtplib.SMTP_SSL(host, porta, timeout=timeout, context=ctx)
    s = smtplib.SMTP(host, porta, timeout=timeout)
    s.starttls(context=ctx)
    return s


def _login(s, usuario, senha):
    """smtplib só aceita senha ASCII; senhas com acento vão por AUTH PLAIN em UTF-8."""
    try:
        (usuario + senha).encode("ascii")
        s.login(usuario, senha)
        return
    except UnicodeEncodeError:
        pass
    import base64
    s.ehlo_or_helo_if_needed()
    token = base64.b64encode(("\0%s\0%s" % (usuario, senha)).encode("utf-8")).decode("ascii")
    code, resp = s.docmd("AUTH", "PLAIN " + token)
    if code != 235:
        raise smtplib.SMTPAuthenticationError(code, resp)


def testar_login(cfg, senha):
    """Retorna (ok, mensagem). Só faz login e sai: não envia nada."""
    emp = empresa(cfg)
    if not emp.get("smtp"):
        return False, "Servidor de envio (SMTP) não definido."
    try:
        with _conectar(emp, 30) as s:
            _login(s, cfg["email"], senha)
        return True, "Login em %s OK." % emp["smtp"]
    except smtplib.SMTPAuthenticationError:
        return False, "E-mail ou senha recusados por %s." % emp["smtp"]
    except (OSError, smtplib.SMTPException) as e:
        return False, "Não foi possível conectar a %s: %s" % (emp["smtp"], e)


def copiar_para_enviados(cfg, senha, dados):
    """Grava a mensagem na pasta Enviados via IMAP (o SMTP não faz isso sozinho)."""
    emp = empresa(cfg)
    if not emp.get("imap"):
        return "Cópia em Enviados não configurada (sem servidor IMAP)."
    try:
        im = imaplib.IMAP4_SSL(emp["imap"], int(emp.get("porta_imap") or 993),
                               ssl_context=ssl.create_default_context())
        im.login(cfg["email"], senha)
        pastas = []  # (flags, nome) de cada linha do LIST: (\Flags) "delim" nome
        for l in im.list()[1] or []:
            r = re.match(r'\((.*?)\) (?:NIL|"[^"]*") (.+)$', l.decode(errors="replace"))
            if r:
                pastas.append((r.group(1), r.group(2).strip('"')))
        pasta = next((n for f, n in pastas if "\\Sent" in f), None) or next(
            (n for f, n in pastas if re.search(r"(^|[./])(Sent|Enviados|Itens Enviados)$", n, re.I)), "INBOX.Sent")
        im.append('"%s"' % pasta, "\\Seen", imaplib.Time2Internaldate(time.time()), dados)
        im.logout()
        return "Cópia salva em '%s'." % pasta
    except Exception as e:  # cópia é opcional: o e-mail já foi enviado
        return "Aviso: e-mail enviado, mas não consegui salvar a cópia em Enviados (%s)." % e

# ---------------------------------------------------------------- comandos
def cmd_status(_):
    cfg = ler_config()
    if not cfg:
        print(json.dumps({"configurado": False, "config": CONFIG,
                          "perfil_empresa": perfil_empresa().get("nome") or None}, ensure_ascii=False))
        return 1
    emp = empresa(cfg)
    out = {k: cfg.get(k) for k in ("nome", "cargo", "email", "meu_email")}
    out.update({"empresa": emp.get("nome"), "smtp": emp.get("smtp"), "configurado": configurado(),
                "config": CONFIG})
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["configurado"] else 1


def cmd_testar(_):
    cfg = ler_config()
    senha = cfg and ler_senha(cfg["email"])
    if not senha:
        print("Envio não configurado. Rode: enviar_email.py configurar")
        return 1
    ok, msg = testar_login(cfg, senha)
    print(msg)
    return 0 if ok else 1


# ---------------------------------------------------------------- contatos
def _agora():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _normal(s):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn").lower()


def _registrar(contatos, nome, email, quando=None, contar=True):
    email = (email or "").strip().lower()
    if "@" not in email:
        return
    c = contatos.setdefault(email, {"nome": "", "envios": 0, "ultimo": ""})
    if nome and nome.strip() and "@" not in nome:
        c["nome"] = nome.strip()
    if contar:
        c["envios"] += 1
        c["ultimo"] = max(c["ultimo"], quando or _agora())


def gravar_contatos(contatos):
    with open(CONTATOS, "w", encoding="utf-8") as f:
        json.dump(contatos, f, ensure_ascii=False, indent=2, sort_keys=True)


def ler_contatos():
    """Agenda local. Na primeira vez, é montada a partir do histórico de envios (envios.log)."""
    if os.path.exists(CONTATOS):
        with open(CONTATOS, encoding="utf-8") as f:
            return json.load(f)
    contatos = {}
    if os.path.exists(LOG):
        with open(LOG, encoding="utf-8-sig") as f:
            for linha in f:
                partes = linha.split(" | ")
                if len(partes) > 1 and partes[1].startswith("para: "):
                    for end in partes[1][6:].split(","):
                        _registrar(contatos, *parseaddr(end), quando=partes[0].strip())
    gravar_contatos(contatos)
    return contatos


def _ordenados(contatos):
    return sorted(contatos.items(), key=lambda kv: (kv[1].get("ultimo", ""), kv[1].get("envios", 0)), reverse=True)


def buscar_contatos(contatos, busca):
    """Contatos cujo nome ou e-mail contém todas as palavras da busca (sem acento, sem maiúsculas)."""
    palavras = _normal(busca).split()
    return [(e, c) for e, c in _ordenados(contatos)
            if all(p in _normal(c.get("nome", "") + " " + e) for p in palavras)]


def _resolver(x, cfg, contatos):
    if x.lower() == "eu":
        return cfg["meu_email"]
    nome, end = parseaddr(x)
    if "@" in end:
        return formataddr((nome, end)) if nome else end
    achados = buscar_contatos(contatos, x)
    if len(achados) == 1:
        e, c = achados[0]
        return formataddr((c["nome"], e)) if c.get("nome") else e
    if not achados:
        raise ValueError("nenhum contato encontrado para '%s'. Use o endereço completo." % x)
    raise ValueError("'%s' corresponde a mais de um contato: %s. Use o endereço completo." % (
        x, ", ".join(e for e, _ in achados[:10])))


def _lista(v, cfg, contatos):
    if not v:
        return []
    if isinstance(v, str):
        v = [x.strip() for x in v.replace(";", ",").split(",")]
    return [_resolver(x.strip(), cfg, contatos) for x in v if x and x.strip()]


def cmd_enviar(a):
    import html as _h
    cfg = ler_config()
    senha = cfg and ler_senha(cfg["email"])
    if not senha:
        print("ERRO: envio não configurado. Rode: enviar_email.py configurar")
        return 2
    emp = empresa(cfg)
    with open(a.mensagem, encoding="utf-8-sig") as f:
        m = json.load(f)

    contatos = ler_contatos()
    try:
        para, cc, cco = (_lista(m.get(k), cfg, contatos) for k in ("para", "cc", "cco"))
    except ValueError as e:
        print("ERRO: %s" % e)
        return 2
    if not para:
        print("ERRO: nenhum destinatário em 'para'.")
        return 2
    assunto = (m.get("assunto") or "").strip()
    if not assunto:
        print("ERRO: assunto vazio.")
        return 2
    if m.get("corpoArquivo"):
        with open(m["corpoArquivo"], encoding="utf-8-sig") as f:
            corpo = f.read()
    else:
        corpo = m.get("corpo", "")
    html = bool(m.get("html"))
    ass = [] if m.get("semAssinatura") else assinatura(cfg)
    img = None if m.get("semAssinatura") else imagem_assinatura(cfg)
    texto_puro = None
    if img and not html:
        # imagem na assinatura exige HTML; o texto original vira a parte texto puro
        texto_puro = corpo.rstrip() + ("\n\n--\n" + "\n".join(ass) if ass else "")
        corpo = _h.escape(corpo.rstrip()).replace("\n", "<br>\n")
        html = True
    if ass:
        if html:
            corpo += "<br><br>--<br>" + "<br>".join(_h.escape(l) for l in ass)
        else:
            corpo = corpo.rstrip() + "\n\n--\n" + "\n".join(ass)
    dominio = cfg["email"].rsplit("@", 1)[-1]
    cid_img = make_msgid(domain=dominio)
    if img:
        corpo += '<br><br><img src="cid:%s" alt="Assinatura" style="max-width:600px;height:auto">' % cid_img[1:-1]
    if html:
        corpo = '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px">%s</div>' % corpo

    anexos = [os.path.abspath(p) for p in (m.get("anexos") or []) if p]
    total = 0
    for p in anexos:
        if not os.path.isfile(p):
            print("ERRO: anexo não encontrado: %s" % p)
            return 2
        total += os.path.getsize(p)
    mb = total / 1048576
    if mb > LIMITE_ANEXOS_MB:
        print("ERRO: anexos somam %.1f MB; o limite é %d MB." % (mb, LIMITE_ANEXOS_MB))
        return 2

    print("De:      %s <%s>" % (nome_remetente(cfg), cfg["email"]))
    print("Para:    %s" % ", ".join(para))
    if cc:
        print("Cc:      %s" % ", ".join(cc))
    if cco:
        print("Cco:     %s" % ", ".join(cco))
    print("Assunto: %s" % assunto)
    print("Anexos:  %d arquivo(s), %.2f MB" % (len(anexos), mb))
    for p in anexos:
        print("         - %s" % os.path.basename(p))
    if img:
        print("Assinatura com imagem: %s" % os.path.basename(img))
    if a.simular:
        print("----- corpo -----")
        print(texto_puro or corpo)
        if img:
            print("[imagem da assinatura: %s]" % os.path.basename(img))
        print("----- SIMULAÇÃO: nada foi enviado -----")
        return 0

    msg = EmailMessage()
    msg["From"] = formataddr((nome_remetente(cfg), cfg["email"]))
    msg["To"] = ", ".join(para)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = assunto
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=dominio)
    if html:
        msg.set_content(texto_puro or "Este e-mail está em HTML.")
        msg.add_alternative(corpo, subtype="html")
        if img:
            tipo = mimetypes.guess_type(img)[0] or "image/png"
            with open(img, "rb") as f:
                msg.get_payload()[1].add_related(f.read(), maintype="image", subtype=tipo.split("/")[1],
                                                 cid=cid_img, disposition="inline",
                                                 filename=os.path.basename(img))
    else:
        msg.set_content(corpo)
    for p in anexos:
        tipo, _ = mimetypes.guess_type(p)
        principal, sub = (tipo or "application/octet-stream").split("/", 1)
        with open(p, "rb") as f:
            msg.add_attachment(f.read(), maintype=principal, subtype=sub, filename=os.path.basename(p))

    try:
        with _conectar(emp, 180) as s:
            _login(s, cfg["email"], senha)
            s.send_message(msg, to_addrs=[parseaddr(x)[1] for x in para + cc + cco])
    except smtplib.SMTPAuthenticationError:
        print("ERRO: e-mail ou senha recusados pelo servidor. Rode: enviar_email.py configurar")
        return 3
    except (OSError, smtplib.SMTPException) as e:
        print("ERRO ao enviar: %s" % e)
        return 3

    print("ENVIADO com sucesso.")
    print(copiar_para_enviados(cfg, senha, msg.as_bytes()))
    agora = _agora()
    with open(LOG, "a", encoding="utf-8") as f:
        f.write("%s | para: %s | assunto: %s | anexos: %s\n" % (
            agora, ", ".join(para + cc), assunto, ", ".join(os.path.basename(p) for p in anexos)))
    proprios = {(cfg.get("email") or "").lower(), (cfg.get("meu_email") or "").lower()}
    for x in para + cc + cco:
        nome, end = parseaddr(x)
        if end.lower() not in proprios:
            _registrar(contatos, nome, end, quando=agora)
    gravar_contatos(contatos)
    return 0


def cmd_contatos(a):
    contatos = ler_contatos()
    if a.importar:
        n = 0
        with open(a.importar, encoding="utf-8-sig") as f:
            for linha in f:
                linha = linha.strip()
                if linha and not linha.startswith("#"):
                    nome, end = parseaddr(linha)
                    if "@" in end:
                        n += end.lower() not in contatos
                        _registrar(contatos, nome, end, contar=False)
        gravar_contatos(contatos)
        print("%d contato(s) novo(s) importado(s); %d na agenda." % (n, len(contatos)))
    if a.nomear:
        end, nome = a.nomear[0].strip().lower(), a.nomear[1]
        if end not in contatos:
            print("ERRO: %s não está na agenda." % end)
            return 2
        contatos[end]["nome"] = nome.strip()
        gravar_contatos(contatos)
    itens = buscar_contatos(contatos, a.busca) if a.busca else _ordenados(contatos)
    print(json.dumps([dict(email=e, **c) for e, c in itens[:a.limite]], ensure_ascii=False, indent=1))
    return 0

# ---------------------------------------------------------------- janela
def cmd_configurar(_):
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox, filedialog
    except ImportError:
        return configurar_terminal()

    cfg = ler_config() or {}
    perfil = perfil_empresa()
    emp0 = empresa(cfg)
    root = tk.Tk()
    root.title("Configurar e-mail - Claude")
    root.resizable(False, False)
    try:
        root.attributes("-topmost", True)
    except tk.TclError:
        pass
    frm = ttk.Frame(root, padding=16)
    frm.grid()

    ttk.Label(frm, text="E-mail no Claude", font=("Segoe UI", 13, "bold")).grid(row=0, column=0, sticky="w")
    ttk.Label(frm, text="Seus dados ficam só neste computador. A senha é guardada protegida pelo sistema.",
              foreground="#555").grid(row=1, column=0, sticky="w", pady=(2, 10))

    vars_ = {}
    entradas = []

    def campo(pai, linha, chave, rotulo, valor, largura=40, oculto=False):
        ttk.Label(pai, text=rotulo).grid(row=linha, column=0, sticky="w", pady=2, padx=(0, 10))
        v = tk.StringVar(value="" if valor is None else str(valor))
        e = ttk.Entry(pai, textvariable=v, width=largura, show="•" if oculto else "")
        e.grid(row=linha, column=1, sticky="w", pady=2)
        vars_[chave] = v
        entradas.append(e)
        return e

    # --- você
    fv = ttk.LabelFrame(frm, text=" Você ", padding=10)
    fv.grid(row=2, column=0, sticky="we")
    campo(fv, 0, "nome", "Seu nome", cfg.get("nome", ""))
    campo(fv, 1, "cargo", "Cargo", cfg.get("cargo", ""))
    campo(fv, 2, "telefone", "Telefone/WhatsApp (opcional)", cfg.get("telefone", ""))
    dom = perfil.get("dominio")
    campo(fv, 3, "email", "Seu e-mail", cfg.get("email") or ("@" + dom if dom else ""))
    campo(fv, 4, "senha", "Senha do e-mail", "", oculto=True)
    campo(fv, 5, "meu_email", 'E-mail para "manda para mim"', cfg.get("meu_email", ""))
    if cfg.get("email"):
        ttk.Label(fv, text="(senha em branco = manter a atual)", foreground="#777").grid(row=6, column=1, sticky="w")

    # --- empresa e servidor
    fe = ttk.LabelFrame(frm, text=" Empresa e servidor ", padding=10)
    fe.grid(row=3, column=0, sticky="we", pady=(8, 0))
    if perfil.get("nome"):
        ttk.Label(fe, text="Perfil da empresa já incluído na skill: %s" % perfil["nome"],
                  foreground="#1b7f3b").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
    campo(fe, 1, "emp_nome", "Nome da empresa", emp0.get("nome", ""))
    campo(fe, 2, "emp_curto", "Nome curto (remetente)", emp0.get("nome_curto", ""), largura=20)
    ttk.Label(fe, text="Rodapé da assinatura").grid(row=3, column=0, sticky="nw", pady=2, padx=(0, 10))
    rodape = tk.Text(fe, width=40, height=3, wrap="word", font=("Segoe UI", 9), relief="solid", borderwidth=1)
    rodape.grid(row=3, column=1, sticky="w", pady=2)
    rodape.insert("1.0", "\n".join(emp0.get("rodape") or []))
    fs = ttk.Frame(fe)
    fs.grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))
    ttk.Label(fs, text="SMTP").grid(row=0, column=0, sticky="w")
    vars_["smtp"] = tk.StringVar(value=emp0.get("smtp", ""))
    vars_["porta_smtp"] = tk.StringVar(value=str(emp0.get("porta_smtp", "") or ""))
    ttk.Entry(fs, textvariable=vars_["smtp"], width=26).grid(row=0, column=1, padx=4)
    ttk.Entry(fs, textvariable=vars_["porta_smtp"], width=5).grid(row=0, column=2)
    ttk.Label(fs, text="IMAP").grid(row=1, column=0, sticky="w")
    vars_["imap"] = tk.StringVar(value=emp0.get("imap", ""))
    vars_["porta_imap"] = tk.StringVar(value=str(emp0.get("porta_imap", "") or ""))
    ttk.Entry(fs, textvariable=vars_["imap"], width=26).grid(row=1, column=1, padx=4, pady=2)
    ttk.Entry(fs, textvariable=vars_["porta_imap"], width=5).grid(row=1, column=2)
    obs = tk.StringVar()
    ttk.Label(fe, textvariable=obs, foreground="#555", wraplength=430).grid(row=5, column=0, columnspan=2, sticky="w")

    def detectar(_e=None, forcar=True):
        email = vars_["email"].get().strip()
        if "@" not in email:
            return
        if not forcar and vars_["smtp"].get().strip():
            return
        root.config(cursor="watch"); root.update()
        servidores, nota = detectar_servidor(email)
        servidores.update({k: perfil[k] for k in CAMPOS_SERVIDOR if perfil.get(k)})
        root.config(cursor="")
        for k in CAMPOS_SERVIDOR:
            if k in servidores:
                vars_[k].set(str(servidores[k]))
        obs.set(nota)

    ttk.Button(fs, text="Detectar pelo e-mail", command=detectar).grid(row=0, column=3, rowspan=2, padx=(8, 0))
    entradas[3].bind("<FocusOut>", lambda e: detectar(forcar=False))

    # --- assinatura
    fa = ttk.LabelFrame(frm, text=" Assinatura ", padding=10)
    fa.grid(row=4, column=0, sticky="we", pady=(8, 0))
    imagem = {"origem": imagem_assinatura(cfg), "preview": None}
    ttk.Label(fa, text="Imagem").grid(row=0, column=0, sticky="nw", padx=(0, 10))
    fimg = ttk.Frame(fa)
    fimg.grid(row=0, column=1, sticky="w")
    nome_img = tk.StringVar()
    ttk.Label(fimg, textvariable=nome_img, foreground="#555").grid(row=0, column=0, sticky="w")
    prev = ttk.Label(fimg)
    prev.grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

    def mostrar_imagem():
        p = imagem["origem"]
        nome_img.set(os.path.basename(p) if p else "(nenhuma)")
        imagem["preview"] = None
        if p and p.lower().endswith((".png", ".gif")):
            try:
                ph = tk.PhotoImage(file=p)
                fator = max(1, -(-ph.width() // 300), -(-ph.height() // 80))
                imagem["preview"] = ph.subsample(fator, fator)
            except tk.TclError:
                pass
        prev.configure(image=imagem["preview"] or "",
                       text="" if imagem["preview"] or not p else "(prévia só para PNG)")

    usar_texto = tk.BooleanVar(value=cfg.get("usar_texto_assinatura", True) is not False)
    txt = tk.Text(fa, width=40, height=6, wrap="word", font=("Segoe UI", 9), relief="solid", borderwidth=1)

    def alternar_texto():
        txt.configure(state="normal" if usar_texto.get() else "disabled",
                      foreground="#000" if usar_texto.get() else "#999")

    def escolher_imagem():
        p = filedialog.askopenfilename(parent=root, title="Imagem da assinatura",
                                       filetypes=[("Imagens", "*.png *.jpg *.jpeg *.gif"), ("Todos", "*.*")])
        if not p:
            return
        if os.path.getsize(p) > 1048576:
            messagebox.showwarning("Imagem grande", "A imagem tem mais de 1 MB e vai em todo e-mail. "
                                   "Prefira uma versão menor (até ~200 KB).", parent=root)
        imagem["origem"] = p
        usar_texto.set(False)  # quem usa imagem normalmente não quer o texto repetido
        alternar_texto()
        mostrar_imagem()

    def remover_imagem():
        imagem["origem"] = None
        mostrar_imagem()

    ttk.Button(fimg, text="Escolher...", command=escolher_imagem).grid(row=0, column=1, padx=(8, 4))
    ttk.Button(fimg, text="Remover", command=remover_imagem).grid(row=0, column=2)

    ttk.Checkbutton(fa, text="Texto", variable=usar_texto, command=alternar_texto).grid(
        row=1, column=0, sticky="nw", pady=(8, 0))
    txt.grid(row=1, column=1, sticky="w", pady=(8, 0))

    def dados_atuais():
        d = {k: v.get().strip() for k, v in vars_.items()}
        emp = {"nome": d["emp_nome"], "nome_curto": d["emp_curto"],
               "rodape": [l.strip() for l in rodape.get("1.0", "end").splitlines() if l.strip()]}
        return d, emp

    def padrao_dos_campos():
        d, emp = dados_atuais()
        return "\n".join(assinatura_padrao(d, emp))

    def preencher_padrao():
        estado = txt.cget("state")
        txt.configure(state="normal")
        txt.delete("1.0", "end")
        txt.insert("1.0", padrao_dos_campos())
        txt.configure(state=estado)

    if cfg.get("assinatura_personalizada"):
        txt.insert("1.0", "\n".join(cfg["assinatura_personalizada"]))
    else:
        preencher_padrao()
    alternar_texto()
    mostrar_imagem()
    dica = ttk.Frame(fa)
    dica.grid(row=2, column=1, sticky="we")
    ttk.Label(dica, text="Vai no fim de todo e-mail.", foreground="#777").pack(side="left")
    ttk.Button(dica, text="Restaurar padrão", command=preencher_padrao).pack(side="right")

    status = tk.StringVar(value="")
    lbl = ttk.Label(frm, textvariable=status, wraplength=470)
    lbl.grid(row=5, column=0, sticky="w", pady=(10, 6))
    resultado = {"salvo": False}

    def coletar():
        d, emp = dados_atuais()
        if not d["nome"] or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", d["email"]):
            raise ValueError("Preencha seu nome e um e-mail válido.")
        if not d["smtp"]:
            detectar()
            d["smtp"] = vars_["smtp"].get().strip()
            d.update({k: vars_[k].get().strip() for k in CAMPOS_SERVIDOR})
        senha = vars_["senha"].get() or (cfg.get("email") == d["email"] and ler_senha(d["email"])) or ""
        if not senha:
            raise ValueError("Informe a senha do e-mail.")
        for k in ("porta_smtp", "porta_imap"):
            if d[k] and not d[k].isdigit():
                raise ValueError("Porta inválida: %s" % d[k])
        emp.update({k: (int(d[k]) if k.startswith("porta") and d[k] else d[k]) for k in CAMPOS_SERVIDOR})
        novo = dict(cfg)
        novo.update({k: d[k] for k in ("nome", "cargo", "telefone", "email")})
        novo["meu_email"] = d["meu_email"] or d["email"]
        novo["empresa"] = emp
        novo.pop("nome_remetente", None)
        texto = txt.get("1.0", "end").strip()
        # igual à padrão (ou vazia) = não personalizada, para acompanhar mudanças de nome/cargo
        if texto and texto != padrao_dos_campos():
            novo["assinatura_personalizada"] = [l.rstrip() for l in texto.splitlines()]
        else:
            novo.pop("assinatura_personalizada", None)
        novo["usar_texto_assinatura"] = bool(usar_texto.get())
        novo["assinatura_imagem"] = imagem["origem"]
        return novo, senha

    def guardar_imagem(novo):
        """Copia a imagem escolhida para a pasta de configuração (sobrevive se o original sumir)."""
        origem = novo.get("assinatura_imagem")
        destino = None
        if origem:
            destino = os.path.join(pasta_config(), "assinatura_imagem" + os.path.splitext(origem)[1].lower())
            if os.path.abspath(origem) != os.path.abspath(destino):
                shutil.copyfile(origem, destino)
        for f in os.listdir(pasta_config()):
            p = os.path.join(pasta_config(), f)
            if f.startswith("assinatura_imagem.") and p != destino:
                os.remove(p)
        if destino:
            novo["assinatura_imagem"] = destino
        else:
            novo.pop("assinatura_imagem", None)

    def testar(salvar=False):
        try:
            novo, senha = coletar()
        except ValueError as e:
            status.set(str(e)); lbl.configure(foreground="#b00020"); return
        status.set("Testando conexão com %s..." % novo["empresa"].get("smtp")); lbl.configure(foreground="#555")
        root.update()
        ok, msg = testar_login(novo, senha)
        if not ok:
            status.set(msg); lbl.configure(foreground="#b00020"); return
        if not salvar:
            status.set(msg); lbl.configure(foreground="#1b7f3b"); return
        try:
            salvar_senha(novo["email"], senha)
            guardar_imagem(novo)
            gravar_config(novo)
        except Exception as e:
            status.set("Não consegui salvar: %s" % e); lbl.configure(foreground="#b00020"); return
        resultado["salvo"] = True
        messagebox.showinfo("Pronto", "Configuração salva. Já pode pedir ao Claude para enviar e-mails.", parent=root)
        root.destroy()

    bt = ttk.Frame(frm)
    bt.grid(row=6, column=0, sticky="e")
    ttk.Button(bt, text="Testar conexão", command=testar).grid(row=0, column=0, padx=4)
    ttk.Button(bt, text="Salvar", command=lambda: testar(True)).grid(row=0, column=1, padx=4)
    ttk.Button(bt, text="Cancelar", command=root.destroy).grid(row=0, column=2, padx=4)
    for e in entradas:  # Enter salva nos campos de uma linha; nas caixas de texto quebra linha
        e.bind("<Return>", lambda _e: testar(True))

    if os.environ.get("ENVIAR_EMAIL_AUTOFECHAR"):  # usado só para teste automático da janela
        root.after(int(os.environ["ENVIAR_EMAIL_AUTOFECHAR"]), root.destroy)
    root.lift(); root.focus_force()
    root.mainloop()
    print("CONFIGURADO" if resultado["salvo"] else "CANCELADO")
    return 0 if resultado["salvo"] else 1


def configurar_terminal():
    import getpass
    cfg = ler_config() or {}
    nome = input("Seu nome: ").strip()
    cargo = input("Cargo: ").strip()
    tel = input("Telefone/WhatsApp (opcional): ").strip()
    email = input("Seu e-mail: ").strip()
    meu = input('E-mail para "manda para mim" (Enter = o mesmo): ').strip() or email
    emp = empresa({"email": email})
    emp_nome = input("Nome da empresa (Enter = %s): " % (emp.get("nome") or "nenhum")).strip() or emp.get("nome", "")
    smtp = input("Servidor SMTP (Enter = %s): " % emp.get("smtp")).strip() or emp.get("smtp")
    senha = getpass.getpass("Senha do e-mail: ")
    emp.update({"nome": emp_nome, "smtp": smtp})
    cfg.update({"nome": nome, "cargo": cargo, "telefone": tel, "email": email, "meu_email": meu,
                "empresa": {k: emp.get(k) for k in ("nome", "nome_curto", "rodape") + CAMPOS_SERVIDOR}})
    ok, msg = testar_login(cfg, senha)
    print(msg)
    if not ok:
        return 1
    salvar_senha(email, senha)
    gravar_config(cfg)
    print("CONFIGURADO")
    return 0


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Envio de e-mail pela conta do usuário")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("configurar").set_defaults(fn=cmd_configurar)
    sub.add_parser("testar").set_defaults(fn=cmd_testar)
    p = sub.add_parser("enviar")
    p.add_argument("mensagem")
    p.add_argument("--simular", action="store_true")
    p.set_defaults(fn=cmd_enviar)
    p = sub.add_parser("contatos", help="lista/busca a agenda de contatos (mais recentes primeiro)")
    p.add_argument("busca", nargs="?", default="")
    p.add_argument("--importar", metavar="ARQUIVO", help="um endereço por linha (aceita 'Nome <email>')")
    p.add_argument("--nomear", nargs=2, metavar=("EMAIL", "NOME"), help="dá nome a um contato")
    p.add_argument("--limite", type=int, default=30)
    p.set_defaults(fn=cmd_contatos)
    a = ap.parse_args()
    sys.exit(a.fn(a))


if __name__ == "__main__":
    main()
