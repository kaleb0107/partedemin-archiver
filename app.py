#!/usr/bin/env python3
"""
Partedemin Archiver — biblioteca digital comunitária, open source e de acesso livre.
"Conhecimento não deve encontrar barreiras."

Implementação funcional sem dependências externas (Python 3.10+):
- SQLite (banco relacional) + arquivos em disco separados por tipo
  (capas / livros / áudios / autores), prontos para migrar p/ S3.
- Upload comunitário sem conta, download sem login, busca global,
  autores unificados, podcasts com player, painel admin protegido,
  denúncias, rate limiting, validação de arquivo e hash de integridade.

Uso:  python3 app.py            (http://localhost:8000)
Env:  PORT, ADMIN_PASSWORD, SECRET_KEY, DATA_DIR
"""
import hashlib, hmac, html, json, mimetypes, os, re, secrets, shutil
import sqlite3, time, unicodedata, urllib.parse, urllib.request, datetime
import io, subprocess, tempfile, threading, zipfile
from collections import defaultdict, deque
from difflib import SequenceMatcher
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DATA_DIR", BASE))
DATA.mkdir(parents=True, exist_ok=True)
UPLOADS = DATA / "uploads"
DB_PATH = DATA / "partedemin.db"
PORT = int(os.environ.get("PORT", "8000"))
SECRET = os.environ.get("SECRET_KEY", "")
if not SECRET:
    _sf = DATA / ".secret_key"
    if _sf.exists():
        SECRET = _sf.read_text().strip()
    else:
        SECRET = secrets.token_hex(32)
        _sf.write_text(SECRET); _sf.chmod(0o600)




# ---------- Conversor CBR/CBZ -> PDF ----------
CONV_DIR = DATA / "conversoes"
IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}

def _natural_key(name):
    return [int(t) if t.isdigit() else t.lower()
            for t in re.split(r"(\d+)", str(name))]

def _extrair_imagens(fname, data, tmp):
    """Retorna lista de (nome, bytes) de imagens do CBR/CBZ, ordenadas."""
    ext = Path(fname).suffix.lower()
    imagens = []
    if data[:2] == b"PK" or (ext == ".cbz" and data[:4] != b"Rar!"): 
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = [i for i in z.infolist()
                     if Path(i.filename).suffix.lower() in IMG_EXTS
                     and not i.is_dir() and "__MACOSX" not in i.filename]
            if len(infos) > 2000: raise ValueError("arquivo com imagens demais")
            if sum(i.file_size for i in infos) > 2*1024**3:
                raise ValueError("arquivo grande demais depois de aberto")
            for i in infos:
                imagens.append((i.filename, z.read(i)))
    elif data[:4] == b"Rar!" or ext in (".cbr", ".cbz"):
        src = tmp / "entrada.cbr"; src.write_bytes(data)
        out = tmp / "extraido"; out.mkdir()
        # p7zip antigo não abre RAR5; tenta várias ferramentas
        tentativas = [["7zz", "x", "-y", f"-o{out}", str(src)],
                      ["unrar", "x", "-y", str(src), str(out) + "/"],
                      ["7z", "x", "-y", f"-o{out}", str(src)],
                      ["bsdtar", "-xf", str(src), "-C", str(out)]]
        abriu = False
        for cmd in tentativas:
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=600)
            except (FileNotFoundError, subprocess.TimeoutExpired):
                continue
            arquivos = [fp for fp in out.rglob("*") if fp.is_file()
                        and fp.suffix.lower() in IMG_EXTS]
            if arquivos:
                try:
                    from PIL import Image as _Im
                    _im = _Im.open(arquivos[0]); _im.verify()
                    abriu = True; break
                except Exception:
                    for fp in out.rglob("*"):
                        if fp.is_file(): fp.unlink(missing_ok=True)
        if not abriu:
            raise ValueError("não consegui abrir este CBR (arquivo corrompido ou protegido por senha?)")
        for fp in out.rglob("*"):
            if fp.is_file() and fp.suffix.lower() in IMG_EXTS:
                imagens.append((str(fp.relative_to(out)), fp.read_bytes()))
        if len(imagens) > 2000: raise ValueError("arquivo com imagens demais")
    else:
        raise ValueError("formato não reconhecido: envie um arquivo .cbr ou .cbz")
    imagens.sort(key=lambda x: _natural_key(x[0]))
    return imagens

def _preparar_pagina(item, max_w, quality, embed_max):
    from PIL import Image
    nome, raw = item
    try:
        img = Image.open(io.BytesIO(raw))
        fmt, mode, size = img.format, img.mode, img.size
        if fmt == "JPEG" and mode == "RGB" and size[0] <= max_w and len(raw) <= embed_max:
            return raw, size[0], size[1]  # embute original sem decodificar: rapido
        img.load()
    except Exception:
        return None
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    if img.width > max_w:
        img = img.resize((max_w, int(img.height * max_w / img.width)), Image.BILINEAR)
    buf = io.BytesIO(); img.convert("RGB").save(buf, "JPEG", quality=quality)
    return buf.getvalue(), img.size[0], img.size[1]

def _pdf_de_imagens(imagens, out, max_w=1800, quality=80, embed_max=1_200_000):
    """Escreve PDF página a página (JPEG embutido). Páginas preparadas em
    paralelo (4 threads) e embutidas na ordem."""
    from concurrent.futures import ThreadPoolExecutor
    lista = list(imagens)
    with ThreadPoolExecutor(max_workers=4) as ex:
        prontas = list(ex.map(lambda it: _preparar_pagina(it, max_w, quality, embed_max), lista))
    offsets = []
    def obj(n, body):
        offsets.append((n, out.tell()))
        out.write(f"{n} 0 obj\n".encode()); out.write(body); out.write(b"\nendobj\n")
    out.write(b"%PDF-1.4\n")
    paginas = []; capa = None; n = 3
    for pronta in prontas:
        if not pronta: continue
        jpg, w, h = pronta
        if capa is None: capa = jpg
        img_obj, cont_obj, page_obj = n, n + 1, n + 2; n += 3
        obj(img_obj, f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
                     f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
                     f"/Length {len(jpg)} >>\nstream\n".encode() + jpg + b"\nendstream")
        content = f"q {w} 0 0 {h} 0 0 cm /Im{img_obj} Do Q".encode()
        obj(cont_obj, f"<< /Length {len(content)} >>\nstream\n".encode()
            + content + b"\nendstream")
        paginas.append((page_obj, img_obj, cont_obj, w, h))
    if not paginas:
        raise ValueError("as imagens do arquivo não puderam ser lidas")
    kids = " ".join(f"{pg[0]} 0 R" for pg in paginas)
    for page_obj, img_obj, cont_obj, w, h in paginas:
        obj(page_obj, f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] "
                      f"/Resources << /XObject << /Im{img_obj} {img_obj} 0 R >> >> "
                      f"/Contents {cont_obj} 0 R >>".encode())
    obj(2, f"<< /Type /Pages /Kids [{kids}] /Count {len(paginas)} >>".encode())
    obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    xref_pos = out.tell(); total = n
    out.write(f"xref\n0 {total}\n".encode())
    out.write(b"0000000000 65535 f \n")
    pos = dict(offsets)
    for i in range(1, total):
        out.write(f"{pos.get(i, 0):010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {total} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF".encode())
    return len(paginas), capa

def epub_para_pdf(data):
    """EPUB -> PDF de texto (capitulos na ordem do spine)."""
    import xml.etree.ElementTree as ET
    z = zipfile.ZipFile(io.BytesIO(data))
    nomes = z.namelist()
    opf = next((n for n in nomes if n.lower().endswith(".opf")), None)
    ordem = []
    if opf:
        try:
            root = ET.fromstring(z.read(opf))
            ns = {"o": "http://www.idpf.org/2007/opf"}
            base = opf.rsplit("/", 1)[0] + "/" if "/" in opf else ""
            itens = {i.get("id"): i.get("href") for i in root.findall(".//o:item", ns)}
            for ref in root.findall(".//o:itemref", ns):
                href = itens.get(ref.get("idref"))
                if href: ordem.append(base + href.split("#")[0])
        except Exception:
            ordem = []
    if not ordem:
        ordem = sorted(n for n in nomes if n.lower().endswith((".xhtml", ".html", ".htm")))
    paragrafos = []
    for nome in ordem[:400]:
        try: bruto = z.read(nome).decode("utf-8", "ignore")
        except Exception: continue
        bruto = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", bruto)
        bruto = re.sub(r"(?i)</(p|h[1-6]|div|li|br)>", "\n\n", bruto)
        texto = html.unescape(re.sub(r"<[^>]+>", " ", bruto))
        for par in texto.split("\n"):
            par = " ".join(par.split())
            if par: paragrafos.append(par)
    if not paragrafos:
        raise ValueError("não consegui ler o texto deste EPUB")
    import fitz
    doc = fitz.open()
    pagina = doc.new_page(width=420, height=595)
    y = 48
    for par in paragrafos[:6000]:
        linhas = []
        atual = ""
        for palavra in par.split():
            if len(atual) + len(palavra) > 62:
                linhas.append(atual); atual = palavra
            else:
                atual = (atual + " " + palavra).strip()
        if atual: linhas.append(atual)
        for linha in linhas:
            if y > 545:
                pagina = doc.new_page(width=420, height=595); y = 48
            pagina.insert_text((42, y), linha, fontsize=11, fontname="tiro")
            y += 16
        y += 8
    return doc.tobytes()

def _epub_partes(data):
    """Detecta varios livros dentro de um EPUB. Retorna [(titulo_parte, [paragrafos])]."""
    import xml.etree.ElementTree as ET
    z = zipfile.ZipFile(io.BytesIO(data))
    nomes = z.namelist()
    opf = next((n for n in nomes if n.lower().endswith(".opf")), None)
    ordem, meta_titulo, meta_autor = [], "", ""
    if opf:
        try:
            root = ET.fromstring(z.read(opf))
            ns = {"o": "http://www.idpf.org/2007/opf", "dc": "http://purl.org/dc/elements/1.1/"}
            base = opf.rsplit("/", 1)[0] + "/" if "/" in opf else ""
            itens = {i.get("id"): i.get("href") for i in root.findall(".//o:item", ns)}
            for ref in root.findall(".//o:itemref", ns):
                href = itens.get(ref.get("idref"))
                if href: ordem.append(base + href.split("#")[0])
            t = root.find(".//dc:title", ns); a = root.find(".//dc:creator", ns)
            meta_titulo = (t.text or "").strip() if t is not None else ""
            meta_autor = (a.text or "").strip() if a is not None else ""
        except Exception:
            ordem = []
    if not ordem:
        ordem = sorted(n for n in nomes if n.lower().endswith((".xhtml", ".html", ".htm")))
    docs = []
    for nome in ordem[:600]:
        try: bruto = z.read(nome).decode("utf-8", "ignore")
        except Exception: continue
        bruto = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", bruto)
        bruto = re.sub(r"(?i)</(p|h[1-6]|div|li)>", "\n\n", bruto)
        texto = html.unescape(re.sub(r"<[^>]+>", " ", bruto))
        pars = [" ".join(x.split()) for x in texto.split("\n")]
        pars = [x for x in pars if x]
        if pars: docs.append((nome, pars))
    padrao = re.compile(r"(?i)^(livro|volume|vol\.?|parte|book)\s*(\d+|um|dois|três|tres|quatro|cinco|i{1,3}|iv|v)\b")
    partes, atual = [], None
    for _nome_doc, pars in docs:
        cabeca = " ".join(pars[:3])[:120]
        if padrao.search(cabeca) or (len(pars) <= 4 and padrao.search(pars[0][:80])):
            atual = [cabeca, list(pars)]; partes.append(atual)
        elif atual is not None:
            atual[1].extend(pars)
        else:
            atual = [meta_titulo or "Livro 1", list(pars)]; partes.append(atual)
    partes = [(t, ps) for t, ps in partes if len(ps) > 20]
    # nomes de arquivo tipo 1_livro, 2_livro... = livros separados
    chaves = []
    for nome_doc, _pars in docs:
        m = re.search(r"(?:^|/)(\d+)_([a-z0-9-]+)", nome_doc.lower())
        chaves.append(m.group(1) + "_" + m.group(2) if m else None)
    if len(set(k for k in chaves if k)) > 1:
        livros, ordem_chaves = {}, []
        for (nome_doc, pars), chave in zip(docs, chaves):
            if not chave: continue
            if chave not in livros:
                livros[chave] = [chave, []]; ordem_chaves.append(chave)
            livros[chave][1].extend(pars)
        return meta_titulo, meta_autor, [(livros[k][0], livros[k][1]) for k in ordem_chaves]
    # "Parte I" de novo = livro novo (cada livro tem Parte I/II/III)
    if len(partes) > 3:
        livros, atual = [], None
        for t, ps in partes:
            eh_parte1 = bool(re.search(r"(?i)parte\s*(i|1|um)\b", t[:40]))
            if eh_parte1 or atual is None:
                atual = [t, list(ps)]; livros.append(atual)
            else:
                atual[1].extend(ps)
        if len(livros) > 1:
            partes = [(t, ps) for t, ps in livros]
    return meta_titulo, meta_autor, partes

def _pdf_de_paragrafos(paragrafos):
    import fitz
    doc = fitz.open(); pagina = doc.new_page(width=420, height=595); y = 48
    for par in paragrafos[:8000]:
        linhas, atual = [], ""
        for palavra in par.split():
            if len(atual) + len(palavra) > 62:
                linhas.append(atual); atual = palavra
            else:
                atual = (atual + " " + palavra).strip()
        if atual: linhas.append(atual)
        for linha in linhas:
            if y > 545:
                pagina = doc.new_page(width=420, height=595); y = 48
            pagina.insert_text((42, y), linha, fontsize=11, fontname="tiro"); y += 16
        y += 8
    return doc.tobytes()

def converter_cbr_pdf(fname, data, out_path=None):
    """Converte CBR/CBZ em PDF. Com out_path, grava direto no arquivo
    (retorna (None, paginas, capa)); sem, retorna (bytes, paginas, capa)."""
    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        raise ValueError("conversor indisponível no servidor no momento")
    with tempfile.TemporaryDirectory() as td:
        imagens = _extrair_imagens(fname, data, Path(td))
        if not imagens:
            raise ValueError("nenhuma imagem encontrada dentro do arquivo")
        if out_path:
            with open(out_path, "wb") as out:
                paginas, capa = _pdf_de_imagens(imagens, out)
            return None, paginas, capa
        buf = io.BytesIO()
        paginas, capa = _pdf_de_imagens(imagens, buf)
        return buf.getvalue(), paginas, capa

def _serie_do_titulo(title):
    m = re.match(r"^(.*?)\s*[-–—:]?\s*(?:volume|vol\.?|tomo|parte)\s*\d+", title or "", re.I)
    return m.group(1).strip() if m and len(m.group(1).strip()) >= 3 else ""


def _titulo_limpo(titulo):
    t = re.sub(r"\s*\[[^\]]*\]\s*", " ", titulo or "")
    t = re.sub(r"\s+", " ", t).strip(" -–—")
    t = re.sub(r"\bVolumeume\b", "Volume", t, flags=re.I)
    return t or titulo

def _serie_inteligente(titulo):
    t = _titulo_limpo(titulo)
    m = re.match(r"^(.*?)\s*#\s*\d+", t)
    if m and len(m.group(1).strip()) >= 3:
        return m.group(1).strip()
    return _serie_do_titulo(t)

def organizar_livro(conn, book_id):
    """Arruma titulo, serie, ano e genero obvios de uma obra."""
    try:
        b = conn.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not b: return
        titulo = _titulo_limpo(b["title"])
        serie = b["serie"] or _serie_inteligente(b["title"])
        ano = b["year"]
        if not ano:
            m = re.search(r"\[(\d{4})\]", b["title"] or "")
            if m: ano = int(m.group(1))
        if titulo != b["title"] or serie != (b["serie"] or "") or ano != b["year"]:
            conn.execute("UPDATE books SET title=?, serie=?, year=? WHERE id=?",
                         (titulo, serie, ano, book_id))
        # genero: HQ/manga detectavel pelo titulo/serie, e Biografias e o erro classico
        cats = [r[0] for r in conn.execute(
            "SELECT c.name FROM book_categories bc JOIN categories c ON c.id=bc.category_id "
            "WHERE bc.book_id=?", (book_id,))]
        alvo = None
        texto = (titulo + " " + serie).lower()
        if re.search(r"#\s*\d+", titulo) or "quarteto" in texto:
            alvo = "HQ"
        elif "manga" in texto or "mangá" in texto or "lobo solitario" in texto or "lobo solitário" in texto:
            alvo = "Mangá"
        if alvo and (not cats or cats == ["Biografias"] or alvo not in cats and cats == ["Quadrinhos"]):
            conn.execute("DELETE FROM book_categories WHERE book_id=?", (book_id,))
            cat = conn.execute("SELECT id FROM categories WHERE name=?", (alvo,)).fetchone()
            if cat:
                conn.execute("INSERT OR IGNORE INTO book_categories VALUES(?,?)",
                             (book_id, cat[0]))
        conn.commit()
    except Exception:
        pass

def _organizador_periodico():
    while True:
        try:
            conn = db()
            for r in conn.execute("SELECT id FROM books").fetchall():
                organizar_livro(conn, r[0])
            conn.close()
        except Exception:
            pass
        time.sleep(3600)

def linearizar_pdf(data):
    """Reorganiza o PDF p/ abrir rapido no leitor (qpdf)."""
    if len(data) > 80 * 1024 * 1024:
        return data  # grande demais: nao arrisca a memoria do servidor
    try:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / 'in.pdf'; dst = Path(td) / 'out.pdf'
            src.write_bytes(data)
            r = subprocess.run(['qpdf', '--linearize', str(src), str(dst)],
                               capture_output=True, timeout=300)
            if r.returncode in (0, 3) and dst.exists() and dst.stat().st_size > 1024:
                return dst.read_bytes()
    except Exception:
        pass
    return data

def gerar_pdf_leve(pdf_bytes, destino):
    """Recomprime as paginas mirando menos de 45 MB (Kindle)."""
    import pymupdf as fitz
    for max_w, quality in ((1300, 72), (1100, 65), (900, 58)):
        with fitz.open(stream=pdf_bytes, filetype='pdf') as doc:
            def paginas():
                for page in doc:
                    zoom = max_w / max(page.rect.width, 1)
                    pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
                    yield ('p.jpg', pix.tobytes('jpeg', jpg_quality=quality))
            with open(destino, 'wb') as out:
                _pdf_de_imagens(paginas(), out, max_w=max_w, quality=quality,
                                embed_max=10_000_000)
        if destino.stat().st_size <= 45 * 1024 * 1024:
            break
    return destino.stat().st_size

def capa_primeira_pagina_pdf(data):
    """Renderiza a 1ª página do PDF como capa JPEG (ou None)."""
    try:
        import pymupdf as fitz
        with fitz.open(stream=data, filetype="pdf") as doc:
            if not len(doc): return None
            page = doc[0]
            zoom = 900 / max(page.rect.width, 1)
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            return pix.tobytes("jpeg", jpg_quality=85)
    except Exception:
        return None

def _limpar_conversoes():
    try:
        CONV_DIR.mkdir(parents=True, exist_ok=True)
        limite = time.time() - 3600
        for fp in CONV_DIR.iterdir():
            if fp.stat().st_mtime < limite: fp.unlink(missing_ok=True)
    except Exception:
        pass

# ---------- Metadados automáticos (Open Library) ----------
def _http_json(url, timeout=10):
    req=urllib.request.Request(url, headers={"User-Agent":"PartedeminArchiver/1.0 (biblioteca comunitaria)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8","ignore"))

def _norm(t):
    t=unicodedata.normalize("NFKD",str(t).lower())
    return re.sub(r"[^a-z0-9 ]"," ", "".join(c for c in t if not unicodedata.combining(c))).split()

def _sim(a,b):
    A,B=set(_norm(a)),set(_norm(b))
    if not A or not B: return 0
    return len(A&B)/max(len(A),len(B))

def _queries(q):
    base=q.strip()
    simple=re.sub(r"(?i)[\-–—:]?\s*(volume|vol\.?|tomo|parte|cap[ií]tulo)\s*\d+.*$","",base).strip(" -–—:")
    out=[base]
    if simple and simple.lower()!=base.lower(): out.append(simple)
    return out

def _ol(q):
    url=("https://openlibrary.org/search.json?limit=8&fields=title,author_name,"
         "first_publish_year,cover_i,isbn,language,publisher,subject,key&q="
         +urllib.parse.quote(q))
    try: docs=_http_json(url).get("docs",[])
    except Exception: return []
    out=[]
    for d in docs:
        title=(d.get("title") or "").strip()
        if not title: continue
        langs=d.get("language") or []
        out.append({"title":title,"author":", ".join(d.get("author_name") or [])[:120],
            "year":d.get("first_publish_year") or "",
            "cover":(f"https://covers.openlibrary.org/b/id/{d['cover_i']}-L.jpg" if d.get("cover_i") else ""),
            "isbn":(d.get("isbn") or [""])[0],
            "publisher":(d.get("publisher") or [""])[0][:120],
            "language":"Português" if "por" in langs else ("Inglês" if "eng" in langs else ""),
            "subjects":(d.get("subject") or [])[:8],"key":d.get("key") or "","synopsis":"",
            "fonte":"Open Library"})
    return out

def _mangadex(q):
    url=("https://api.mangadex.org/manga?limit=5&includes[]=cover_art&includes[]=author"
         "&includes[]=artist&order[relevance]=desc&title="+urllib.parse.quote(q))
    try: data=_http_json(url).get("data",[])
    except Exception: return []
    out=[]
    for m in data:
        at=m.get("attributes",{}); titles=at.get("title",{})
        alts={}
        for a in at.get("altTitles",[]):
            for k,v in a.items(): alts.setdefault(k,v)
        title=alts.get("pt-br") or titles.get("en") or next(iter(titles.values()),"")
        if not title: continue
        desc=at.get("description",{})
        syn=desc.get("pt-br") or desc.get("en") or ""
        cover=""; authors=[]
        for rel in m.get("relationships",[]):
            if rel.get("type")=="cover_art":
                fn=(rel.get("attributes") or {}).get("fileName")
                if fn: cover=f"https://uploads.mangadex.org/covers/{m['id']}/{fn}.512.jpg"
            if rel.get("type") in ("author","artist"):
                nm=(rel.get("attributes") or {}).get("name")
                if nm and nm not in authors: authors.append(nm)
        out.append({"title":title,"author":", ".join(authors)[:120],
            "year":at.get("year") or "","cover":cover,"isbn":"","publisher":"",
            "language":"Português" if "pt-br" in alts else "",
            "subjects":["comics","manga"],"key":"","synopsis":str(syn)[:2000],
            "fonte":"MangaDex"})
    return out

def _google_books(q):
    url=("https://www.googleapis.com/books/v1/volumes?maxResults=5&q="
         +urllib.parse.quote(q))
    try: items=_http_json(url,timeout=8).get("items",[])
    except Exception: return []
    out=[]
    for it in items:
        v=it.get("volumeInfo",{}); title=(v.get("title") or "").strip()
        if not title: continue
        img=(v.get("imageLinks") or {}).get("thumbnail","").replace("http://","https://")
        isbn=""
        for x in v.get("industryIdentifiers",[]):
            if x.get("type","").startswith("ISBN"): isbn=x.get("identifier",""); break
        out.append({"title":title,"author":", ".join(v.get("authors") or [])[:120],
            "year":(v.get("publishedDate") or "")[:4],"cover":img,"isbn":isbn,
            "publisher":(v.get("publisher") or "")[:120],
            "language":"Português" if v.get("language")=="pt" else "",
            "subjects":(v.get("categories") or [])[:8],"key":"",
            "synopsis":(v.get("description") or "")[:2000],"fonte":"Google Books"})
    return out

def _wikipedia(q):
    """Busca na Wikipedia PT/EN: sinopse e capa da pagina do livro."""
    out=[]
    for lang in ("pt","en"):
        try:
            busca=_http_json(f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search"
                             "&srsearch="+urllib.parse.quote(q+" livro")+"&srlimit=3&format=json",timeout=8)
            for hit in busca.get("query",{}).get("search",[])[:2]:
                titulo=hit.get("title","")
                if _sim(q,titulo)<0.35: continue
                resumo=_http_json(f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/"
                                  +urllib.parse.quote(titulo.replace(" ","_")),timeout=8)
                texto=(resumo.get("extract") or "").strip()
                if not texto: continue
                capa=((resumo.get("originalimage") or {}).get("source")
                      or (resumo.get("thumbnail") or {}).get("source") or "")
                ano=""
                m=re.search(r"\b(1[5-9]\d\d|20[0-2]\d)\b",texto)
                if m: ano=int(m.group(1))
                out.append({"title":titulo,"author":"","year":ano,"cover":capa,"isbn":"",
                            "publisher":"","language":"Português" if lang=="pt" else "Inglês",
                            "subjects":[],"synopsis":texto[:2000],"fonte":"Wikipedia","key":""})
        except Exception:
            pass
    return out

def buscar_metadados(q):
    q=q.strip()[:120]
    if len(q)<3: return []
    candidatos=[]
    for query in _queries(q):
        candidatos+=_ol(query)
    candidatos+=_mangadex(_queries(q)[-1])
    candidatos+=_wikipedia(_queries(q)[-1])
    if len(candidatos)<3: candidatos+=_google_books(q)
    # dedupe + ranking por semelhanca com a busca e presenca de capa
    seen=set(); out=[]
    for c in candidatos:
        k=(" ".join(_norm(c["title"]))," ".join(_norm(c["author"])))
        if k in seen: continue
        seen.add(k)
        c["_score"]=_sim(q,c["title"])*2+(0.5 if c["cover"] else 0)+(0.3 if c["author"] else 0)
        out.append(c)
    # fusao inteligente: completa capa/sinopse/ano faltantes com outra fonte
    for c in out:
        for o in out:
            if o is c: continue
            if _sim(c["title"],o["title"])<0.5: continue
            if not c["cover"] and o["cover"]: c["cover"]=o["cover"]
            if not c["synopsis"] and o["synopsis"]: c["synopsis"]=o["synopsis"]
            if not c["year"] and o["year"]: c["year"]=o["year"]
            if not c["author"] and o["author"]: c["author"]=o["author"]
    out.sort(key=lambda c:-c["_score"])
    out=[c for c in out if c["_score"]>=0.4][:6]
    for item in out[:3]:
        if item.get("key") and not item["synopsis"]:
            try:
                w=_http_json("https://openlibrary.org"+item["key"]+".json",timeout=8)
                desc=w.get("description") or ""
                if isinstance(desc,dict): desc=desc.get("value") or ""
                item["synopsis"]=str(desc).strip()[:2000]
            except Exception: pass
    for item in out:
        item.pop("key",None); item["score"]=round(item.pop("_score"),2)
    return out

def baixar_capa_url(url):
    """Baixa capa só de hosts conhecidos, validando imagem. Retorna (nome,bytes) ou None."""
    try:
        host=urllib.parse.urlparse(url).hostname or ""
        if host not in ("covers.openlibrary.org","uploads.mangadex.org","books.google.com","books.googleusercontent.com","upload.wikimedia.org"): return None
        req=urllib.request.Request(url, headers={"User-Agent":"PartedeminArchiver/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data=r.read(MAX_IMAGE+1)
        if len(data)>MAX_IMAGE or len(data)<100: return None
        if data[:3]==b"\xff\xd8\xff": ext=".jpg"
        elif data[:8]==b"\x89PNG\r\n\x1a\n": ext=".png"
        elif data[:4]==b"RIFF" and data[8:12]==b"WEBP": ext=".webp"
        else: return None
        return ("capa"+ext, data)
    except Exception:
        return None

# ---------- Armazenamento S3 (bucket) ----------
def _env(*names):
    for n in names:
        v=os.environ.get(n,"").strip()
        if v: return v
    return ""
S3_ENDPOINT=_env("S3_ENDPOINT","ENDPOINT").rstrip("/")
S3_BUCKET=_env("S3_BUCKET","BUCKET")
S3_KEY=_env("S3_ACCESS_KEY_ID","ACCESS_KEY_ID")
S3_SECRET=_env("S3_SECRET_ACCESS_KEY","SECRET_ACCESS_KEY")
S3_REGION=_env("S3_REGION","REGION") or "auto"
S3_ON=bool(S3_ENDPOINT and S3_BUCKET and S3_KEY and S3_SECRET)

def _s3_sign(method,key,query,headers,payload_hash,amzdate,datestamp):
    host=urllib.parse.urlparse(S3_ENDPOINT).netloc
    uri="/"+S3_BUCKET+"/"+urllib.parse.quote(key,safe="/")
    canon_headers="".join(f"{k}:{v}\n" for k,v in sorted(headers.items()))
    signed=";".join(sorted(headers))
    canon="\n".join([method,uri,query,canon_headers,signed,payload_hash])
    scope=f"{datestamp}/{S3_REGION}/s3/aws4_request"
    to_sign="\n".join(["AWS4-HMAC-SHA256",amzdate,scope,
                        hashlib.sha256(canon.encode()).hexdigest()])
    def H(k,m): return hmac.new(k,m.encode(),hashlib.sha256).digest()
    k=H(("AWS4"+S3_SECRET).encode(),datestamp); k=H(k,S3_REGION); k=H(k,"s3")
    k=H(k,"aws4_request")
    sig=hmac.new(k,to_sign.encode(),hashlib.sha256).hexdigest()
    return uri,signed,sig,scope

def s3_put(key,data,mime):
    now=datetime.datetime.now(datetime.timezone.utc)
    amzdate=now.strftime("%Y%m%dT%H%M%SZ"); datestamp=now.strftime("%Y%m%d")
    host=urllib.parse.urlparse(S3_ENDPOINT).netloc
    ph=hashlib.sha256(data).hexdigest()
    headers={"host":host,"x-amz-content-sha256":ph,"x-amz-date":amzdate}
    uri,signed,sig,scope=_s3_sign("PUT",key,"",headers,ph,amzdate,datestamp)
    req=urllib.request.Request(S3_ENDPOINT+uri,data=data,method="PUT")
    req.add_header("Content-Type",mime)
    req.add_header("x-amz-content-sha256",ph); req.add_header("x-amz-date",amzdate)
    req.add_header("Authorization",
        f"AWS4-HMAC-SHA256 Credential={S3_KEY}/{scope}, SignedHeaders={signed}, Signature={sig}")
    with urllib.request.urlopen(req,timeout=600) as r:
        return r.status in (200,201,204)

def s3_delete(key):
    try:
        now=datetime.datetime.now(datetime.timezone.utc)
        amzdate=now.strftime("%Y%m%dT%H%M%SZ"); datestamp=now.strftime("%Y%m%d")
        host=urllib.parse.urlparse(S3_ENDPOINT).netloc
        ph=hashlib.sha256(b"").hexdigest()
        headers={"host":host,"x-amz-content-sha256":ph,"x-amz-date":amzdate}
        uri,signed,sig,scope=_s3_sign("DELETE",key,"",headers,ph,amzdate,datestamp)
        req=urllib.request.Request(S3_ENDPOINT+uri,method="DELETE")
        req.add_header("x-amz-content-sha256",ph); req.add_header("x-amz-date",amzdate)
        req.add_header("Authorization",
            f"AWS4-HMAC-SHA256 Credential={S3_KEY}/{scope}, SignedHeaders={signed}, Signature={sig}")
        urllib.request.urlopen(req,timeout=60).read()
    except Exception:
        pass

def s3_presigned(key,expires=3600,disposition=None,mime=None):
    now=datetime.datetime.now(datetime.timezone.utc)
    amzdate=now.strftime("%Y%m%dT%H%M%SZ"); datestamp=now.strftime("%Y%m%d")
    host=urllib.parse.urlparse(S3_ENDPOINT).netloc
    scope=f"{datestamp}/{S3_REGION}/s3/aws4_request"
    q={"X-Amz-Algorithm":"AWS4-HMAC-SHA256","X-Amz-Credential":f"{S3_KEY}/{scope}",
       "X-Amz-Date":amzdate,"X-Amz-Expires":str(expires),"X-Amz-SignedHeaders":"host"}
    if disposition: q["response-content-disposition"]=disposition
    if mime: q["response-content-type"]=mime
    query="&".join(f"{urllib.parse.quote(k,safe='')}={urllib.parse.quote(v,safe='')}"
                   for k,v in sorted(q.items()))
    uri,signed,sig,_=_s3_sign("GET",key,query,{"host":host},"UNSIGNED-PAYLOAD",amzdate,datestamp)
    return f"{S3_ENDPOINT}{uri}?{query}&X-Amz-Signature={sig}"

MAX_BOOK = 1024 * 1024 * 1024
MAX_AUDIO = 500 * 1024 * 1024
MAX_IMAGE = 8 * 1024 * 1024
BOOK_EXTS = {".pdf", ".epub", ".txt", ".mobi", ".zip"}
AUDIO_EXTS = {".mp3", ".ogg", ".wav", ".m4a"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
CATEGORIES = ["Ficção","Fantasia","Romance","Terror","Suspense","Mistério",
    "Filosofia","História","Ciência","Tecnologia","Psicologia","Educação",
    "Poesia","Literatura brasileira","Literatura estrangeira","Biografias",
    "Desenvolvimento pessoal","Quadrinhos","HQ","Mangá","Podcast","Sociedade","Cultura"]

# ---------------------------------------------------------------- utilidades
def esc(x): return html.escape(str(x or ""), quote=True)
def slugify(text):
    t = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    t = re.sub(r"[^a-zA-Z0-9]+", "-", t).strip("-").lower()
    return t[:80] or "obra"
def norm(text):
    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return t.lower().strip()
def human_size(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024: return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"
def fmt_date(ts):
    return time.strftime("%d/%m/%Y", time.localtime(ts)) if ts else "—"
def cover_svg(title, author):
    palette=[("#3d2c29","#e8dcc8"),("#24352e","#e3e8d8"),("#2b3040","#dde3f0"),
             ("#40262e","#f0dde2"),("#33301f","#ece5cf"),("#26333d","#d8e6ec"),
             ("#3a2f45","#e6ddf2"),("#453423","#f2e4cf")]
    bg,fg=palette[int(hashlib.md5(title.encode()).hexdigest()[:4],16)%len(palette)]
    words,lines,cur=esc(title[:70]).split(),[],""
    for w in words:
        if len(cur)+len(w)>17 and cur: lines.append(cur); cur=w
        else: cur=(cur+" "+w).strip()
    if cur: lines.append(cur)
    tspans="".join(f'<tspan x="52" dy="{0 if i==0 else 36}">{l}</tspan>' for i,l in enumerate(lines[:5]))
    svg=f'''<svg xmlns="http://www.w3.org/2000/svg" width="400" height="600" viewBox="0 0 400 600">
<rect width="400" height="600" fill="{bg}"/>
<rect x="0" width="26" height="600" fill="#000" fill-opacity=".28"/>
<rect x="26" width="2" height="600" fill="{fg}" fill-opacity=".35"/>
<rect x="44" y="40" width="312" height="520" fill="none" stroke="{fg}" stroke-opacity=".45"/>
<text x="52" y="86" font-family="monospace" font-size="11" letter-spacing="4" fill="{fg}" fill-opacity=".75">PARTDEMIN ARCHIVER</text>
<line x1="52" y1="104" x2="120" y2="104" stroke="{fg}" stroke-opacity=".6"/>
<text x="52" y="180" font-family="Georgia,serif" font-size="31" fill="{fg}">{tspans}</text>
<text x="52" y="500" font-family="Georgia,serif" font-style="italic" font-size="19" fill="{fg}">{esc(author[:38])}</text>
</svg>'''
    return svg.encode()

# ---------------------------------------------------------------- banco
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

SCHEMA = """
CREATE TABLE IF NOT EXISTS authors(id INTEGER PRIMARY KEY, name TEXT NOT NULL,
  slug TEXT UNIQUE NOT NULL, bio TEXT DEFAULT '', nationality TEXT DEFAULT '',
  photo_file_id INTEGER, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS categories(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, slug TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY, kind TEXT NOT NULL,
  stored_name TEXT NOT NULL, original_name TEXT NOT NULL, mime TEXT NOT NULL,
  size INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS books(id INTEGER PRIMARY KEY, title TEXT NOT NULL,
  slug TEXT UNIQUE NOT NULL, author_id INTEGER NOT NULL REFERENCES authors(id),
  synopsis TEXT DEFAULT '', language TEXT DEFAULT 'Português', year INTEGER,
  publisher TEXT DEFAULT '', edition TEXT DEFAULT '', isbn TEXT DEFAULT '', serie TEXT DEFAULT '',
  cover_file_id INTEGER REFERENCES files(id), downloads INTEGER DEFAULT 0, reads INTEGER DEFAULT 0,
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS book_categories(book_id INTEGER REFERENCES books(id) ON DELETE CASCADE,
  category_id INTEGER REFERENCES categories(id), PRIMARY KEY(book_id, category_id));
CREATE TABLE IF NOT EXISTS book_files(book_id INTEGER REFERENCES books(id) ON DELETE CASCADE, edition TEXT DEFAULT '',
  file_id INTEGER REFERENCES files(id), format TEXT NOT NULL, PRIMARY KEY(book_id, file_id));
CREATE TABLE IF NOT EXISTS podcasts(id INTEGER PRIMARY KEY, title TEXT NOT NULL,
  slug TEXT UNIQUE NOT NULL, program TEXT DEFAULT '', creator TEXT NOT NULL,
  description TEXT DEFAULT '', category TEXT DEFAULT '', language TEXT DEFAULT 'Português',
  cover_file_id INTEGER REFERENCES files(id), created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS podcast_episodes(id INTEGER PRIMARY KEY,
  podcast_id INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
  title TEXT NOT NULL, description TEXT DEFAULT '', duration TEXT DEFAULT '',
  audio_file_id INTEGER REFERENCES files(id), external_url TEXT DEFAULT '',
  downloads INTEGER DEFAULT 0, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS avaliacoes(book_id INTEGER, ip_hash TEXT, nota INTEGER, PRIMARY KEY(book_id, ip_hash));
CREATE TABLE IF NOT EXISTS visitas(dia TEXT PRIMARY KEY, total INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS acessos(dia TEXT, origem TEXT, pais TEXT, aparelho TEXT,
  total INTEGER DEFAULT 0, PRIMARY KEY(dia, origem, pais, aparelho));
CREATE TABLE IF NOT EXISTS downloads(id INTEGER PRIMARY KEY, file_id INTEGER,
  book_id INTEGER, episode_id INTEGER, ip_hash TEXT, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY, target_type TEXT NOT NULL,
  target_id INTEGER NOT NULL, reason TEXT NOT NULL, contact TEXT DEFAULT '',
  status TEXT DEFAULT 'aberta', created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS administrators(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_books_title ON books(title);
CREATE INDEX IF NOT EXISTS idx_books_author ON books(author_id);
CREATE INDEX IF NOT EXISTS idx_authors_name ON authors(name);
CREATE INDEX IF NOT EXISTS idx_podcasts_title ON podcasts(title);
"""

def hash_password(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000)
    return f"{salt}${dk.hex()}"
def check_password(pw, stored):
    try:
        salt, _ = stored.split("$", 1)
        return hmac.compare_digest(hash_password(pw, salt), stored)
    except Exception:
        return False

def unique_slug(conn, table, base):
    slug, i = base, 2
    while conn.execute(f"SELECT 1 FROM {table} WHERE slug=?", (slug,)).fetchone():
        slug = f"{base}-{i}"; i += 1
    return slug

def get_or_create_author(conn, name):
    name = " ".join(str(name).split())[:120]
    row = conn.execute("SELECT * FROM authors WHERE lower(name)=lower(?)", (name,)).fetchone()
    if row: return row
    slug = unique_slug(conn, "authors", slugify(name))
    cur = conn.execute("INSERT INTO authors(name,slug,created_at) VALUES(?,?,?)",
                       (name, slug, int(time.time())))
    return conn.execute("SELECT * FROM authors WHERE id=?", (cur.lastrowid,)).fetchone()

def store_file(conn, kind, filename, data):
    ext = Path(filename).suffix.lower()
    stored = f"{secrets.token_hex(12)}{ext}"
    folder = {"capa": "capas", "livro": "livros", "audio": "audios", "autor": "autores"}[kind]
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    if S3_ON:
        key = f"{folder}/{stored}"
        if not s3_put(key, data, mime):
            raise RuntimeError("falha ao guardar no bucket")
        stored = "s3/" + key
    else:
        dest = UPLOADS / folder / stored
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    cur = conn.execute(
        "INSERT INTO files(kind,stored_name,original_name,mime,size,sha256,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (kind, stored, Path(filename).name[:200], mime, len(data),
         hashlib.sha256(data).hexdigest(), int(time.time())))
    return cur.lastrowid

def delete_file_row(conn, file_id):
    if not file_id: return
    row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if not row: return
    if row["stored_name"].startswith("s3/"):
        if S3_ON: s3_delete(row["stored_name"][3:])
    else:
        folder = {"capa": "capas", "livro": "livros", "audio": "audios", "autor": "autores"}[row["kind"]]
        try: (UPLOADS / folder / row["stored_name"]).unlink(missing_ok=True)
        except Exception: pass
    conn.execute("DELETE FROM files WHERE id=?", (file_id,))

SEED_BOOKS = [
    ("Dom Casmurro", "Machado de Assis", "Literatura brasileira", 1899, "Português",
     "Bentinho conta, já velho e desconfiado, a história do seu amor por Capitu — e da dúvida que o consumiu: traiu ou não traiu? O romance mais debatido da literatura brasileira, em domínio público.",
     "dom-casmurro.txt"),
    ("Memórias Póstumas de Brás Cubas", "Machado de Assis", "Literatura brasileira", 1881, "Português",
     "Um defunto autor narra a própria vida com ironia afiada. O livro que inaugurou o realismo no Brasil, em domínio público.",
     "memorias-postumas.txt"),
    ("Os Lusíadas", "Luís de Camões", "Poesia", 1572, "Português",
     "A epopeia das navegações portuguesas em dez cantos. Obra fundadora da língua portuguesa, em domínio público.",
     "os-lusiadas.txt"),
    ("The Adventures of Sherlock Holmes", "Arthur Conan Doyle", "Mistério", 1892, "Inglês",
     "Doze casos do detetive mais famoso da literatura, incluindo 'Um Escândalo na Boêmia' e 'A Liga dos Cabeças Vermelhas'. Domínio público.",
     "sherlock-holmes.txt"),
]
SEED_AUTHORS = {
    "Machado de Assis": ("Joaquim Maria Machado de Assis (1839–1908), maior nome da literatura brasileira, fundador da Academia Brasileira de Letras.", "Brasileira"),
    "Luís de Camões": ("Luís Vaz de Camões (c. 1524–1580), poeta maior da língua portuguesa.", "Portuguesa"),
    "Arthur Conan Doyle": ("Arthur Conan Doyle (1859–1930), médico e escritor escocês, criador de Sherlock Holmes.", "Britânica"),
}

def _backup_diario():
    try:
        if not S3_ON: return
        marca = DATA / '.ultimo-backup'
        hoje = time.strftime('%Y-%m-%d')
        if marca.exists() and marca.read_text().strip() == hoje: return
        if DB_PATH.exists():
            s3_put('backups/partedemin-' + hoje + '.db', DB_PATH.read_bytes(), 'application/octet-stream')
            marca.write_text(hoje)
    except Exception:
        pass

def init_db():
    for d in ("capas", "livros", "audios", "autores"):
        (UPLOADS / d).mkdir(parents=True, exist_ok=True)
    conn = db(); conn.executescript(SCHEMA)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(books)")]
    if "reads" not in cols:
        conn.execute("ALTER TABLE books ADD COLUMN reads INTEGER DEFAULT 0")
    bf_cols = [r[1] for r in conn.execute("PRAGMA table_info(book_files)")]
    if "edition" not in bf_cols:
        conn.execute("ALTER TABLE book_files ADD COLUMN edition TEXT DEFAULT ''")
    if "serie" not in cols:
        conn.execute("ALTER TABLE books ADD COLUMN serie TEXT DEFAULT ''")
    for r in conn.execute("SELECT id,title FROM books WHERE serie='' OR serie IS NULL").fetchall():
        serie = _serie_do_titulo(r["title"])
        if serie:
            conn.execute("UPDATE books SET serie=? WHERE id=?", (serie, r["id"]))
    conn.commit()
    for c in CATEGORIES:
        conn.execute("INSERT OR IGNORE INTO categories(name,slug) VALUES(?,?)", (c, slugify(c)))
    _au, _ap = os.environ.get("ADMIN_USERNAME", ""), os.environ.get("ADMIN_PASSWORD", "")
    if _au and _ap:
        conn.execute("INSERT INTO administrators(username,password_hash,created_at) VALUES(?,?,?) "
                     "ON CONFLICT(username) DO UPDATE SET password_hash=excluded.password_hash",
                     (_au, hash_password(_ap), int(time.time())))
    if not conn.execute("SELECT 1 FROM administrators LIMIT 1").fetchone():
        pw = os.environ.get("ADMIN_PASSWORD", "")
        if not pw:
            pw = secrets.token_urlsafe(12)
            cred = DATA / "ADMIN_CREDENTIALS.txt"
            cred.write_text(f"Usuário: admin\nSenha: {pw}\nTroque definindo ADMIN_PASSWORD e apagando o usuário no banco.\n")
            cred.chmod(0o600)
            print(f"[admin] senha gerada e salva em {cred}")
        conn.execute("INSERT INTO administrators(username,password_hash,created_at) VALUES(?,?,?)",
                     ("admin", hash_password(pw), int(time.time())))
    if False:  # acervo comeca vazio; livros de teste removidos a pedido do Kaleb
        for title, author, cat, year, lang, syn, fname in SEED_BOOKS:
            src = BASE / "seed_data" / fname
            if not src.exists(): continue
            a = get_or_create_author(conn, author)
            if author in SEED_AUTHORS and not a["bio"]:
                bio, nat = SEED_AUTHORS[author]
                conn.execute("UPDATE authors SET bio=?, nationality=? WHERE id=?", (bio, nat, a["id"]))
            cover_id = store_file(conn, "capa", slugify(title) + ".svg", cover_svg(title, author))
            slug = unique_slug(conn, "books", slugify(title))
            cur = conn.execute(
                "INSERT INTO books(title,slug,author_id,synopsis,language,year,cover_file_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (title, slug, a["id"], syn, lang, year, cover_id, int(time.time())))
            book_id = cur.lastrowid
            cat_row = conn.execute("SELECT id FROM categories WHERE name=?", (cat,)).fetchone()
            if cat_row:
                conn.execute("INSERT OR IGNORE INTO book_categories VALUES(?,?)", (book_id, cat_row["id"]))
            fid = store_file(conn, "livro", fname, src.read_bytes())
            conn.execute("INSERT INTO book_files VALUES(?,?,?)", (book_id, fid, "TXT"))
    conn.commit(); conn.close()

# ---------------------------------------------------------------- interface
CSS = """
:root{--bg:#121110;--surface:#1a1917;--surface2:#22201d;--accent:#b49aff;
--text:#ece7db;--muted:#9a958a;--green:#6BCB9B;--border:#2e2b26;--danger:#ff7a7a}
html[data-theme=light]{--bg:#f6f4fb;--surface:#ffffff;--surface2:#efeafd;
--text:#1b1a24;--muted:#5d5d6e;--border:#ddd6f2;--accent:#6d4fe0}
*{box-sizing:border-box}body{margin:0;color:var(--text);background:var(--bg) radial-gradient(rgba(236,231,219,.025) 1px,transparent 1px);background-size:22px 22px;
font-family:Georgia,'Times New Roman',serif;line-height:1.55}
a{color:inherit;text-decoration:none}a:hover{color:var(--accent)}
.wrap{max-width:1180px;margin:0 auto;padding:0 20px}
header{position:sticky;top:0;z-index:20;background:color-mix(in srgb,var(--bg) 88%,transparent);
backdrop-filter:blur(10px);border-bottom:1px solid var(--border)}
.nav{display:flex;align-items:center;gap:22px;padding:14px 0;flex-wrap:wrap}
.logo{font-size:1.25rem;letter-spacing:.04em}.logo b{color:var(--accent);font-weight:normal}
.logo small{display:block;font-size:.58rem;letter-spacing:.42em;color:var(--muted);font-family:monospace}
.nav nav{display:flex;gap:18px;font-size:.98rem;flex-wrap:wrap}
.search{margin-left:auto;display:flex;gap:8px}
input,select,textarea{background:var(--surface);color:var(--text);border:1px solid var(--border);
border-radius:10px;padding:10px 12px;font:inherit;font-size:.95rem;width:100%}
input:focus,select:focus,textarea:focus{outline:2px solid var(--accent);outline-offset:1px}
.btn{display:inline-block;background:var(--text);color:#171512!important;border:0;cursor:pointer;
padding:11px 22px;border-radius:3px;font:inherit;font-weight:bold;transition:.2s}
.btn:hover{background:var(--accent)}
.btn.ghost{background:transparent;color:var(--text)!important;border:1px solid var(--border)}
.btn.small{padding:7px 14px;font-size:.9rem}.btn.danger{background:var(--danger)}
.icon-btn{background:var(--surface);border:1px solid var(--border);color:var(--text);
border-radius:999px;width:42px;height:42px;cursor:pointer;font-size:1.05rem;flex:none}
.hero{padding:74px 0 44px;text-align:left}
.hero .kicker{font-family:monospace;letter-spacing:.4em;font-size:.72rem;color:var(--accent)}
.hero h1{font-size:clamp(2.8rem,7vw,5rem);line-height:1.02;margin:.25em 0;font-weight:normal;letter-spacing:-.01em}
.hero h1 em{color:var(--accent)}
.hero p{color:var(--muted);font-size:1.18rem;max-width:620px}
.hero .actions{display:flex;gap:14px;margin-top:28px;flex-wrap:wrap}
section{padding:30px 0}h2{font-weight:normal;font-size:1.7rem;margin:0 0 18px;border-top:1px solid var(--border);padding-top:22px}
h2 .more{font-size:.9rem;color:var(--accent);float:right;margin-top:10px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:22px}
.card{background:transparent;border:0;overflow:hidden}
.card:hover img{outline:1px solid var(--accent);outline-offset:3px}
.card img{width:100%;aspect-ratio:2/3;object-fit:cover;display:block;background:var(--surface2)}
.card .body{padding:12px 2px;border-top:1px solid var(--border);margin-top:12px}.card h3{margin:0 0 4px;font-size:1.02rem;font-weight:normal;line-height:1.3}
.card .meta{color:var(--muted);font-size:.86rem}
.list .card{display:flex}.list .card img{width:84px;aspect-ratio:2/3}
.list{grid-template-columns:1fr}
.chips{display:flex;gap:10px;flex-wrap:wrap}
.chip{border-bottom:1px solid var(--border);padding:6px 2px;margin-right:18px;font-size:.95rem}
.chip:hover{border-color:var(--accent)}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:16px}
.stat{border-top:2px solid var(--text);padding:16px 4px;text-align:left}
.stat b{display:block;font-size:2.2rem;font-weight:normal}
.stat span{color:var(--muted);font-size:.88rem}
.filters{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:22px}
.filters>*{flex:1 1 150px}.filters .btn{flex:0 0 auto}
.detail{display:grid;grid-template-columns:280px 1fr;gap:38px;padding:44px 0}
.detail img.cover{width:100%;border-radius:16px;border:1px solid var(--border)}
.detail h1{font-weight:normal;font-size:2.5rem;margin:0 0 6px;line-height:1.15}
.byline{color:var(--muted);font-size:1.1rem}.byline a{color:var(--accent)}
table.meta{border-collapse:collapse;margin:20px 0}table.meta td{padding:6px 22px 6px 0;color:var(--muted)}
table.meta td:first-child{font-family:monospace;font-size:.78rem;letter-spacing:.12em;text-transform:uppercase}
.form{max-width:720px}.form label{display:block;margin:16px 0 6px;color:var(--muted);font-size:.92rem}
.form .row{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.check{display:flex;gap:10px;align-items:flex-start;margin:20px 0;color:var(--muted);font-size:.94rem}
.check input{width:auto;margin-top:5px}
.notice{background:var(--surface2);border:1px solid var(--accent);border-radius:14px;padding:16px 20px;margin:20px 0}
.error{border-color:var(--danger)}.ok{border-color:var(--green)}
.empty{color:var(--muted);text-align:center;padding:56px 0;font-size:1.05rem}
.player{background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:20px;margin:16px 0}
.player audio{width:100%;margin-top:10px}
.speeds{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
.speeds button{background:var(--surface2);color:var(--text);border:1px solid var(--border);
border-radius:999px;padding:5px 13px;cursor:pointer;font:inherit;font-size:.85rem}
.rec-dia{display:grid;grid-template-columns:180px 1fr;gap:28px;border-top:1px solid var(--line);border-bottom:1px solid var(--line);padding:26px 0}.rec-dia img{width:180px;aspect-ratio:2/3;object-fit:cover}.rec-frase{font-style:italic;color:var(--muted);margin:6px 0 0}.support{display:grid;grid-template-columns:1fr 240px;gap:40px;align-items:center;
border:1px solid var(--border);padding:34px;background:var(--surface)}
.support img{width:220px;height:220px;object-fit:contain;background:#fff;padding:10px}
.support h2{border:0;padding:0}

footer{border-top:1px solid var(--border);margin-top:60px;padding:36px 0;color:var(--muted);font-size:.92rem}
.admin-table{width:100%;border-collapse:collapse;font-size:.94rem}

.avaliacao{display:flex;align-items:center;gap:14px;margin:14px 0}
.estrelas button{background:none;border:none;font-size:1.5rem;color:var(--muted);cursor:pointer;padding:0 2px}
.estrelas button:hover,.estrelas button.on{color:#e8b93e}
.enviando{position:fixed;inset:0;background:rgba(10,9,8,.88);z-index:99;display:none;align-items:center;justify-content:center;flex-direction:column;gap:22px;text-align:center}
.enviando.on{display:flex}
.livro-anim{width:120px;height:84px;perspective:600px;position:relative}
.livro-anim .capa{position:absolute;inset:0;background:#f4ecd8;border-radius:4px 10px 10px 4px;box-shadow:0 10px 30px rgba(0,0,0,.5)}
.livro-anim .folha{position:absolute;top:3px;bottom:3px;left:50%;width:48%;background:#fffdf4;border-radius:0 8px 8px 0;transform-origin:left center;animation:virar 1.1s ease-in-out infinite}
.livro-anim .folha:nth-child(3){animation-delay:.18s;background:#f8f1de}
.livro-anim .folha:nth-child(4){animation-delay:.36s;background:#efe4c8}
@keyframes virar{0%{transform:rotateY(0)}55%,100%{transform:rotateY(-178deg)}}
.enviando p{color:#f2f0f7;font-size:1.05rem;margin:0}
.enviando small{color:#9a958a}
.reader:fullscreen{background:#000;overflow:hidden;padding:0;display:flex;flex-direction:column}
.reader:fullscreen .reader-bar{position:fixed;top:0;right:0;z-index:5;padding:10px;gap:8px}
.reader:fullscreen .reader-bar>*{display:none}
.reader:fullscreen #papel,.reader:fullscreen #noturno,.reader:fullscreen #tela-cheia{display:inline-block;opacity:.85}
.reader:fullscreen .reader-progress,.reader:fullscreen .reader-dica{display:none}
.reader:fullscreen .reader-stage{flex:1;display:flex;align-items:center;justify-content:center;overflow:hidden;touch-action:none}
.reader-bar{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:10px}
.reader-title{flex:1;min-width:140px}
.reader-nav{display:flex;align-items:center;gap:8px}
.reader-progress{height:4px;background:var(--line,#333);border-radius:2px;margin-bottom:14px}
.reader-progress #bar{height:100%;width:0;background:var(--accent);border-radius:2px;transition:width .2s}
.reader-stage{text-align:center;cursor:pointer}
.reader-stage canvas{max-width:100%;height:auto;box-shadow:0 4px 24px rgba(0,0,0,.45)}
.admin-table td,.admin-table th{padding:10px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top}
.sr{position:absolute;left:-9999px}



"""

JS = """
const root=document.documentElement;
const saved=localStorage.getItem('pa-theme'); if(saved) root.dataset.theme=saved;
function toggleTheme(){const t=root.dataset.theme==='light'?'dark':'light';
 root.dataset.theme=t; localStorage.setItem('pa-theme',t);}
function setView(v){const g=document.getElementById('results'); if(!g)return;
 g.classList.toggle('list',v==='list'); localStorage.setItem('pa-view',v);}
document.addEventListener('DOMContentLoaded',()=>{
 if(localStorage.getItem('pa-view')==='list') setView('list');
 document.querySelectorAll('[data-speed]').forEach(b=>b.addEventListener('click',()=>{
   const a=document.getElementById(b.dataset.target); if(a) a.playbackRate=parseFloat(b.dataset.speed);}));
 document.querySelectorAll('[data-seek]').forEach(b=>b.addEventListener('click',()=>{
   const a=document.getElementById(b.dataset.target); if(a) a.currentTime+=parseFloat(b.dataset.seek);}));
 const q=document.getElementById('global-q'), box=document.getElementById('suggest');
 if(q&&box){let t; q.addEventListener('input',()=>{clearTimeout(t);
   t=setTimeout(async()=>{const v=q.value.trim(); if(v.length<2){box.innerHTML='';return;}
     try{const r=await fetch('/api/sugestoes?q='+encodeURIComponent(v)); const d=await r.json();
       box.innerHTML=d.map(s=>'<a class="chip" href="'+s.url+'">'+s.label+'</a>').join(' ');
     }catch(e){}},220);});}
});
"""

def layout(title, body, description="Biblioteca digital comunitária, open source e de acesso livre. Conhecimento não deve encontrar barreiras."):
    return f"""<!DOCTYPE html><html lang="pt-BR" data-theme="dark"><head>
<meta charset="utf-8"><meta name="google-site-verification" content="E5j9V6twp-qjf8rFrfzpKrZuodLnR99mxchCqYVMGsw"><meta name="viewport" content="width=1280">
<title>{esc(title)} · Partedemin Archiver</title>
<meta name="description" content="{esc(description)}">
<meta property="og:title" content="{esc(title)} · Partedemin Archiver">
<meta property="og:description" content="{esc(description)}">
<meta property="og:type" content="website">
<link rel="stylesheet" href="/static/style.css"></head><body>
<header><div class="wrap nav">
<a class="logo" href="/"><b>Partedemin</b> Archiver<small>BIBLIOTECA LIVRE</small></a>
<nav aria-label="Principal">
<a href="/explorar">Explorar</a><a href="/livros">Livros</a>
<a href="/podcasts">Podcasts</a><a href="/autores">Autores</a>
<a href="/contribuir">Enviar obra</a><a href="/converter">Converter CBR</a><a href="/apoiar">Contribuir</a></nav>
<form class="search" action="/busca" method="get" role="search">
<label class="sr" for="global-q">Pesquisar no acervo</label>
<input id="global-q" name="q" type="search" placeholder="Buscar título, autor, podcast…" autocomplete="off">
<button class="btn small" type="submit">Buscar</button>
<button class="icon-btn" type="button" onclick="toggleTheme()" aria-label="Alternar tema claro/escuro">◐</button>
</form></div><div class="wrap"><div id="suggest" class="chips" style="padding-bottom:10px"></div></div></header>
<main class="wrap">{body}</main>
<footer><div class="wrap">
<p><b>Partedemin Archiver</b> — Conhecimento não deve encontrar barreiras.</p>
<p>Biblioteca comunitária de obras em domínio público ou sob licença que permite distribuição.
Encontrou algo sem autorização? Use o botão “Denunciar” na página da obra.</p>
<p><a href="/contribuir">Enviar uma obra</a> · <a href="/livros">Livros</a> ·
<a href="/podcasts">Podcasts</a> · <a href="/autores">Autores</a> · <a href="/apoiar">Contribuir para manter o site de pé</a></p>
</div></footer><div class="enviando" id="enviando"><div class="livro-anim"><div class="capa"></div><div class="folha"></div><div class="folha"></div><div class="folha"></div></div><p id="enviando-texto">Enviando sua obra…</p><small>arquivo grande demora um pouquinho, não fecha a página 📚</small></div>
<script>document.querySelectorAll('form[enctype="multipart/form-data"]').forEach(function(f){{f.addEventListener('submit',function(){{if(f.id==='form-converter')return;var inp=f.querySelector('input[type=file]');var t=document.getElementById('enviando-texto');if(inp&&inp.files&&inp.files[0]){{var mb=(inp.files[0].size/1048576).toFixed(1);t.textContent='Enviando '+inp.files[0].name+' ('+mb+' MB)…';}}document.getElementById('enviando').classList.add('on');}});}});</script>

<script>
(function(){{
if(!('serviceWorker' in navigator) || !('indexedDB' in window)) return;
navigator.serviceWorker.register('/sw.js').catch(function(){{}});
function toast(msg,link){{
  var t=document.createElement('div');
  t.style.cssText='position:fixed;left:16px;right:16px;bottom:16px;z-index:100;'
   +'background:#22201d;color:#f2f0f7;border:1px solid #b49aff;border-radius:10px;'
   +'padding:14px 16px;font-size:.95rem;box-shadow:0 8px 30px rgba(0,0,0,.5)';
  t.textContent=msg;
  if(link){{var a=document.createElement('a');a.href=link;a.textContent=' Ver a obra →';
    a.style.color='#b49aff';t.appendChild(a);}}
  document.body.appendChild(t);
  setTimeout(function(){{t.remove();}},12000);
  return t;
}}
navigator.serviceWorker.addEventListener('message',function(e){{
  if(e.data&&e.data.tipo==='envio-concluido')
    toast('✅ "'+e.data.titulo+'" foi enviada e já está na biblioteca!',e.data.url);
}});

var painel=null, processando=false;
function mostrarPainel(){{
  if(!painel){{
    painel=document.createElement('div');
    painel.style.cssText='position:fixed;left:16px;right:16px;bottom:16px;z-index:101;'
     +'background:#22201d;color:#f2f0f7;border:1px solid #b49aff;border-radius:12px;'
     +'padding:16px;box-shadow:0 8px 30px rgba(0,0,0,.5);max-height:60vh;overflow:auto';
    painel.innerHTML='<strong>📚 Envios em segundo plano</strong>'
     +'<button style="float:right;background:none;border:none;color:#f2f0f7;'
     +'font-size:1.1rem;cursor:pointer">✕</button><div class="itens"></div>';
    painel.querySelector('button').onclick=function(){{painel.style.display='none';}};
    document.body.appendChild(painel);
  }}
  painel.style.display='block';
}}
function linhaEnvio(item){{
  mostrarPainel();
  var div=document.createElement('div');
  div.style.cssText='margin-top:12px';
  var mb=item.files.reduce(function(a,f){{return a+(f[3].size||0);}},0)/1048576;
  div.innerHTML='<div style="display:flex;justify-content:space-between;gap:8px">'
   +'<span></span><span><span class="pct">0%</span> '
   +'<button class="cancelar" title="Cancelar envio" style="background:none;border:none;'
   +'color:#ff7a7a;cursor:pointer;font-size:1rem">✕</button></span></div>'
   +'<div style="background:#121110;border-radius:99px;height:10px;margin-top:6px;overflow:hidden">'
   +'<div class="barra" style="background:#b49aff;height:100%;width:0%;transition:width .3s"></div></div>'
   +'<small style="color:#9a958a">'+mb.toFixed(1)+' MB</small>';
  div.querySelector('span').textContent=item.titulo;
  painel.querySelector('.itens').appendChild(div);
  return div;
}}
function enviarItem(db,item){{
  return new Promise(function(resolve){{
    var div=linhaEnvio(item);
    var fd=new FormData();
    item.fields.forEach(function(par){{fd.append(par[0],par[1]);}});
    item.files.forEach(function(f){{fd.append(f[0],f[3],f[1]);}});
    var xhr=new XMLHttpRequest();
    xhr.open('POST',item.url);
    xhr.upload.onprogress=function(e){{
      if(e.lengthComputable){{
        var pct=Math.round(e.loaded/e.total*100);
        div.querySelector('.barra').style.width=pct+'%';
        div.querySelector('.pct').textContent=pct>=100?'processando…':pct+'%';
      }}}};
    xhr.onload=function(){{
      if(xhr.status>=200&&xhr.status<400){{
        div.querySelector('.barra').style.width='100%';
        div.querySelector('.pct').textContent='✅ pronto';
        var t=db.transaction('fila','readwrite');
        t.objectStore('fila').delete(item.id);
        t.oncomplete=function(){{resolve(true);}};
        toast('✅ "'+item.titulo+'" já está na biblioteca!',xhr.responseURL);
      }}else{{
        div.querySelector('.pct').textContent='⚠️ falhou ('+xhr.status+'), tenta dnv ao reabrir';
        resolve(false);
      }}}};
    xhr.onerror=function(){{
      div.querySelector('.pct').textContent='⚠️ sem conexão, fica na fila';
      resolve(false);}};
    div.querySelector('.cancelar').onclick=function(){{
      xhr.abort();
      var t=db.transaction('fila','readwrite');
      t.objectStore('fila').delete(item.id);
      div.remove();
      toast('Envio cancelado: '+item.titulo);
      resolve(false);
    }};
    xhr.send(fd);
  }});
}}
function processarFila(){{
  if(processando) return;
  abrirDB().then(function(db){{
    var q=db.transaction('fila').objectStore('fila').getAll();
    q.onsuccess=function(){{
      if(!q.result.length) return;
      processando=true;
      var itens=q.result;
      var aviso=toast('📚 '+itens.length+' envio(s) em segundo plano — toca aqui pra ver o progresso');
      aviso.style.cursor='pointer';
      aviso.onclick=mostrarPainel;
      (function proximo(i){{
        if(i>=itens.length){{processando=false;return;}}
        enviarItem(db,itens[i]).then(function(){{proximo(i+1);}});
      }})(0);
    }};
  }}).catch(function(){{}});
}}
processarFila();

function abrirDB(){{return new Promise(function(res,rej){{
  var r=indexedDB.open('partedemin-envios',1);
  r.onupgradeneeded=function(){{r.result.createObjectStore('fila',{{keyPath:'id'}});}};
  r.onsuccess=function(){{res(r.result);}}; r.onerror=function(){{rej(r.error);}};}});}}
document.querySelectorAll('form[enctype="multipart/form-data"]').forEach(function(f){{
  if(f.action.indexOf('/converter')>=0) return; // conversor precisa da tela de resultado
  f.addEventListener('submit',function(ev){{
    var arquivos=[];var temArquivo=false;
    f.querySelectorAll('input[type=file]').forEach(function(inp){{
      if(inp.files) for(var i=0;i<inp.files.length;i++){{
        temArquivo=true;
        arquivos.push([inp.name,inp.files[i].name,inp.files[i].type,inp.files[i]]);}}}});
    if(!temArquivo) return;
    ev.preventDefault();
    var fd=new FormData(f);var campos=[];
    fd.forEach(function(v,k){{if(typeof v==='string')campos.push([k,v]);}});
    var titulo=(fd.get('title')||'Sua obra').toString();
    abrirDB().then(function(db){{
      var item={{id:Date.now()+'-'+Math.random().toString(36).slice(2),
        url:f.action,fields:campos,files:arquivos,titulo:titulo}};
      var t=db.transaction('fila','readwrite');
      t.objectStore('fila').put(item);
      t.oncomplete=function(){{
        document.getElementById('enviando').classList.remove('on');
        toast('📚 "'+titulo+'" está sendo enviada em segundo plano. '
          +'Pode continuar navegando ou fechar a aba — avisamos aqui quando entrar.');
        navigator.serviceWorker.ready.then(function(reg){{
          if(reg.sync) reg.sync.register('enviar-obras').catch(function(){{}});
          if(reg.active) reg.active.postMessage({{tipo:'processar-agora'}});
        }});
        f.reset();
        processarFila();
      }};
    }}).catch(function(){{f.submit();}});
  }});
}});
}})();
</script>
<script src="/static/app.js"></script></body></html>"""

BOOK_SELECT = """SELECT b.*, a.name AS author_name, a.slug AS author_slug,
 (SELECT GROUP_CONCAT(c.name, ', ') FROM book_categories bc JOIN categories c ON c.id=bc.category_id
  WHERE bc.book_id=b.id) AS categories,
 (SELECT GROUP_CONCAT(bf.format, ', ') FROM book_files bf WHERE bf.book_id=b.id) AS formats, (SELECT COUNT(*) FROM book_files bf2 WHERE bf2.book_id=b.id) AS n_files
 FROM books b JOIN authors a ON a.id=b.author_id"""

def book_card(b):
    cover = f"/arquivo/{b['cover_file_id']}" if b["cover_file_id"] else f"/capa/{b['slug']}.svg"
    return f"""<article class="card"><a href="/livros/{b['slug']}">
<img src="{cover}" alt="Capa de {esc(b['title'])}" loading="lazy"></a>
<div class="body"><h3><a href="/livros/{b['slug']}">{esc(b['title'])}</a></h3>
<div class="meta"><a href="/autores/{b['author_slug']}">{esc(b['author_name'])}</a>
{f" · {b['year']}" if b['year'] else ''}<br>{esc(b['categories'] or '')}
{f" · {esc(b['formats'])}" if b['formats'] else ''} · ↓ {b['downloads']} · 📖 {b['reads']}{' · 📚 ' + str(b['n_files']) + ' edições' if b['n_files'] > 1 else ''}</div></div></article>"""

def podcast_card(p):
    cover = f"/arquivo/{p['cover_file_id']}" if p["cover_file_id"] else f"/capa/{p['slug']}.svg"
    return f"""<article class="card"><a href="/podcasts/{p['slug']}">
<img src="{cover}" alt="Capa de {esc(p['title'])}" loading="lazy"></a>
<div class="body"><h3><a href="/podcasts/{p['slug']}">{esc(p['title'])}</a></h3>
<div class="meta">{esc(p['program'] or p['creator'])} · {esc(p['category'] or 'Podcast')}
<br>{p['episodes']} episódio(s)</div></div></article>"""

def stats_html(conn):
    s = {
        "Livros no acervo": conn.execute("SELECT COUNT(*) c FROM books").fetchone()["c"],
        "Autores": conn.execute("SELECT COUNT(DISTINCT author_id) c FROM books").fetchone()["c"],
        "Podcasts": conn.execute("SELECT COUNT(*) c FROM podcasts").fetchone()["c"],
        "Episódios": conn.execute("SELECT COUNT(*) c FROM podcast_episodes").fetchone()["c"],
        "Downloads": conn.execute("SELECT COALESCE(SUM(downloads),0) c FROM books").fetchone()["c"]
                   + conn.execute("SELECT COALESCE(SUM(downloads),0) c FROM podcast_episodes").fetchone()["c"],
    }
    return '<div class="stats">' + "".join(
        f'<div class="stat"><b>{v}</b><span>{k}</span></div>' for k, v in s.items()) + "</div>"

# ---------------------------------------------------------------- páginas
def rec_dia_html(conn):
    import datetime, hashlib
    hoje = datetime.date.today().isoformat()
    livros = conn.execute(BOOK_SELECT + " WHERE length(b.synopsis)>60").fetchall()
    if not livros: return ""
    idx = int(hashlib.md5(hoje.encode()).hexdigest(), 16) % len(livros)
    b = livros[idx]
    frases = ["Separado pra hoje, sem algoritmo empurrando nada:",
              "Se for ler uma coisa hoje, que seja essa:",
              "Da prateleira de quem cuida do arquivo, pra você:",
              "Um clássico que merece sair da estante hoje:"]
    frase = frases[int(hashlib.md5((hoje+"f").encode()).hexdigest(),16) % len(frases)]
    return f"""<section><div class="rec-dia">
    <img src="{('/arquivo/' + str(b['cover_file_id'])) if b['cover_file_id'] else '/capa/' + b['slug'] + '.svg'}" alt="Capa de {esc(b['title'])}">
    <div><div class="kicker">RECOMENDAÇÃO DO DIA</div>
    <p class="rec-frase">{frase}</p>
    <h2 style="margin:4px 0"><a href="/livros/{b['slug']}">{esc(b['title'])}</a></h2>
    <p class="meta">de {esc(b['author_name'])}{" · " + str(b['year']) if b['year'] else ""}</p>
    <p>{esc((b['synopsis'] or '')[:280])}</p>
    <p><a class="btn" href="/ler/{b['slug']}">Ler agora</a>
    <a class="btn ghost" href="/livros/{b['slug']}">Ver a obra</a></p>
    </div></div></section>"""

def prateleiras_html(conn):
    import datetime, hashlib
    hoje = datetime.date.today().isoformat()
    cats = conn.execute("""SELECT c.name, COUNT(bc.book_id) n FROM categories c
        JOIN book_categories bc ON bc.category_id=c.id GROUP BY c.id HAVING n>=3""").fetchall()
    if not cats: return ""
    cats = sorted(cats, key=lambda c: hashlib.md5((hoje+c["name"]).encode()).hexdigest())[:3]
    titulos = {"HQ":"Pra quem vive de quadrinhos","Mangá":"Mangá pra maratonar",
               "Terror":"Pra ler com a luz acesa","Romance":"Histórias de amor e de gente",
               "Ficção":"Mundos que não existem (ainda)","Ciência":"Ciência de verdade",
               "Cultura":"Brasil profundo","Fantasia":"Espada, magia e estrada"}
    blocos = ""
    for c in cats:
        livros = conn.execute(BOOK_SELECT + """ JOIN book_categories bc2 ON bc2.book_id=b.id
            JOIN categories c2 ON c2.id=bc2.category_id WHERE c2.name=?
            ORDER BY b.downloads DESC, b.reads DESC LIMIT 5""", (c["name"],)).fetchall()
        if not livros: continue
        titulo = titulos.get(c["name"], "Prateleira de " + c["name"])
        blocos += (f'<section><h2>{esc(titulo)} '
                   f'<a class="more" href="/livros?genero={urllib.parse.quote(c["name"])}">ver tudo →</a></h2>'
                   f'<div class="grid">{"".join(book_card(b) for b in livros)}</div></section>')
    return blocos

def page_home(conn):
    recent = conn.execute(BOOK_SELECT + " ORDER BY (CASE WHEN lower(b.title) LIKE '%after man%' OR lower(b.title) LIKE '%senhor dos an%' OR lower(b.title) LIKE '%quarteto%' OR lower(b.title) LIKE '%lobo solit%' OR lower(b.title) LIKE '%cret%' THEN 100 ELSE 0 END) + b.downloads*3 + b.reads*2 DESC LIMIT 10").fetchall()
    popular = conn.execute(BOOK_SELECT + " ORDER BY b.downloads DESC, b.created_at DESC LIMIT 10").fetchall()
    cats = conn.execute("""SELECT c.*, COUNT(bc.book_id) n FROM categories c
        LEFT JOIN book_categories bc ON bc.category_id=c.id
        GROUP BY c.id ORDER BY n DESC, c.name LIMIT 14""").fetchall()
    pods = conn.execute("""SELECT p.*, COUNT(e.id) episodes FROM podcasts p
        LEFT JOIN podcast_episodes e ON e.podcast_id=p.id
        GROUP BY p.id ORDER BY p.created_at DESC LIMIT 6""").fetchall()
    authors = conn.execute("""SELECT a.*, COUNT(b.id) n FROM authors a
        JOIN books b ON b.author_id=a.id GROUP BY a.id
        ORDER BY n DESC, a.name LIMIT 8""").fetchall()
    body = f"""
<div class="hero"><div class="kicker">BIBLIOTECA LIVRE · ARQUIVO COLETIVO</div>
<h1>Preservar também<br>é <em>resistir</em>.</h1>
<p>Uma biblioteca feita por quem lê: livros e podcasts livres, guardados
coletivamente para que nenhuma obra desapareça — sem conta, sem paywall,
sem pedir permissão para conhecer.</p>
<div class="actions"><a class="btn" href="/livros">Explorar biblioteca</a>
<a class="btn ghost" href="/contribuir">Enviar uma obra</a></div></div>
<section id="continuar" style="display:none"><h2>Continuar lendo</h2><div class="grid" id="continuar-grid"></div></section>
<script>(function(){{var itens=[];for(var i=0;i<localStorage.length;i++){{var k=localStorage.key(i);if(k.indexOf('leitura-')===0 && k!=='leitura-papel'){{var slug=k.slice(8);itens.push({{slug:slug,pag:localStorage.getItem(k),titulo:localStorage.getItem('titulo-'+slug)||slug.replaceAll('-',' ')}});}}}}if(!itens.length)return;document.getElementById('continuar').style.display='';document.getElementById('continuar-grid').innerHTML=itens.map(function(it){{return '<article class=card><div class=card-body><h3><a href=/ler/'+it.slug+'>'+it.titulo+'</a></h3>'+'<div class=meta>parou na página '+it.pag+' · <a href=/ler/'+it.slug+'>continuar →</a></div></div></article>';}}).join('');}})();</script>
{rec_dia_html(conn)}
<section><h2>Recém-adicionados <a class="more" href="/livros">ver todos →</a></h2>
<div class="grid">{''.join(book_card(b) for b in recent) or '<p class="empty">Nenhum livro ainda. Seja a primeira pessoa a enviar uma obra.</p>'}</div></section>
<section><h2>Populares</h2>
<div class="grid">{''.join(book_card(b) for b in popular)}</div></section>
{prateleiras_html(conn)}
<section><h2>Categorias em destaque</h2><div class="chips">
{''.join(f'<a class="chip" href="/livros?genero={urllib.parse.quote(c["name"])}">{esc(c["name"])} · {c["n"]}</a>' for c in cats)}
</div></section>
<section><h2>Podcasts recentes <a class="more" href="/podcasts">ver todos →</a></h2>
{('<div class="grid">' + ''.join(podcast_card(p) for p in pods) + '</div>') if pods else
 '<p class="empty">Nenhum podcast ainda. <a href="/contribuir/podcast" style="color:var(--accent)">Publique o primeiro →</a></p>'}
</section>
<section><h2>Autores em destaque <a class="more" href="/autores">ver todos →</a></h2>
<div class="chips">{''.join(f'<a class="chip" href="/autores/{a["slug"]}">{esc(a["name"])} · {a["n"]} obra(s)</a>' for a in authors)}</div></section>
<section><h2>O acervo em números</h2>{stats_html(conn)}</section>
<section id="apoiar"><div class="support"><div>
<h2>Manter o arquivo de pé</h2>
<p style="color:var(--muted)">O Partedemin Archiver é livre para quem lê, mas a
hospedagem do site custa todo mês. Se este arquivo te ajudou, contribua com
qualquer valor pelo Pix — qualquer valor ajuda a manter a biblioteca no ar,
preservando obras para quem vem depois.</p>
<p style="font-family:monospace;font-size:.85rem;color:var(--muted)">Aponte a câmera para o QR Code ou use a chave Pix <b>kelviskaleb2@gmail.com</b>. <a href="/apoiar" style="color:var(--accent)">Página de contribuição →</a></p>
</div><img src="/static/pix-qr.jpg" alt="QR Code Pix para contribuir com a hospedagem do Partedemin Archiver">
</div></section>"""
    return layout("Preservar também é resistir", body)

def page_support():
    body = """<section><div class="kicker">APOIO · PIX</div>
<h1 style="font-size:clamp(30px,6vw,52px)">Contribuir para deixar o site em pé</h1>
<p style="color:var(--muted);max-width:680px">O Partedemin Archiver é livre para quem lê:
sem conta, sem paywall, sem anúncio. Mas a hospedagem do site custa todo mês, e é
a contribuição de quem usa que mantém a biblioteca no ar, preservando obras para
quem vem depois.</p>
<p style="max-width:680px"><b>Qualquer valor vale.</b> Dois reais, cinco, o que couber
no seu bolso — cada contribuição ajuda a pagar a hospedagem e deixar o arquivo de pé.</p>
<div class="support" style="margin-top:26px"><div>
<h2 style="margin-top:0">Chave Pix</h2>
<p style="font-family:monospace;font-size:1.05rem;word-break:break-all" id="pixkey">kelviskaleb2@gmail.com</p>
<button class="btn" type="button" onclick="navigator.clipboard&&navigator.clipboard.writeText('kelviskaleb2@gmail.com');this.textContent='Chave copiada ✓'">Copiar chave Pix</button>
<p style="color:var(--muted);margin-top:18px">Favorecido: Kelvis Kaleb da Conceição.<br>
Ou aponte a câmera do celular para o QR Code ao lado.</p>
<p style="color:var(--muted)">Quer ajudar de outro jeito? <a href="/contribuir" style="color:var(--accent)">Envie uma obra para o arquivo →</a></p>
</div><img src="/static/pix-qr.jpg" alt="QR Code Pix para contribuir com a hospedagem do Partedemin Archiver">
</div></section>"""
    return layout("Contribuir para deixar o site em pé", body,
                  "Contribua com qualquer valor pelo Pix e ajude a manter o Partedemin Archiver no ar.")


def page_books(conn, q):
    where, params = [], []
    if q.get("genero"):
        where.append("EXISTS(SELECT 1 FROM book_categories bc JOIN categories c ON c.id=bc.category_id WHERE bc.book_id=b.id AND c.name=?)")
        params.append(q["genero"][0])
    if q.get("autor"):
        where.append("a.name LIKE ?"); params.append(f"%{q['autor'][0]}%")
    if q.get("idioma"):
        where.append("b.language=?"); params.append(q["idioma"][0])
    if q.get("ano"):
        where.append("b.year=?"); params.append(q["ano"][0])
    if q.get("formato"):
        where.append("EXISTS(SELECT 1 FROM book_files bf WHERE bf.book_id=b.id AND bf.format=?)")
        params.append(q["formato"][0].upper())
    destaque = ("(CASE WHEN lower(b.title) LIKE '%after man%' OR lower(b.title) LIKE '%senhor dos an%' "
                "OR lower(b.title) LIKE '%quarteto%' OR lower(b.title) LIKE '%lobo solit%' "
                "OR lower(b.title) LIKE '%cret%' OR lower(b.title) LIKE '%dracula%' "
                "OR lower(b.title) LIKE '%frankenstein%' OR lower(b.title) LIKE '%dom casmurro%' "
                "THEN 100 ELSE 0 END) + (CASE WHEN lower(b.title) LIKE '%after man%' OR lower(b.title) LIKE '%senhor dos an%' THEN 150 ELSE 0 END) + b.downloads*3 + b.reads*2 + "
                "(CASE WHEN EXISTS(SELECT 1 FROM book_categories bc JOIN categories c "
                "ON c.id=bc.category_id WHERE bc.book_id=b.id AND c.name IN ('HQ','Mangá')) "
                "THEN 40 ELSE 0 END) DESC, b.created_at DESC")
    order = {"recentes": "b.created_at DESC", "populares": "b.downloads DESC",
             "titulo": "b.title ASC", "destaques": destaque}.get(
             q.get("ordem", ["destaques"])[0], destaque)
    sql = BOOK_SELECT + (" WHERE " + " AND ".join(where) if where else "") + f" ORDER BY {order}"
    books = conn.execute(sql, params).fetchall()
    cats = [r["name"] for r in conn.execute("SELECT name FROM categories ORDER BY name")]
    langs = [r["language"] for r in conn.execute("SELECT DISTINCT language FROM books ORDER BY 1")]
    def opts(values, current):
        return "".join(f'<option {"selected" if v==current else ""}>{esc(v)}</option>' for v in values)
    body = f"""
<section><h2>Livros</h2>
<form class="filters" method="get" action="/livros">
<select name="genero" aria-label="Gênero"><option value="">Todos os gêneros</option>{opts(cats, q.get('genero',[''])[0])}</select>
<input name="autor" placeholder="Autor" value="{esc(q.get('autor',[''])[0])}" aria-label="Autor">
<select name="idioma" aria-label="Idioma"><option value="">Todos os idiomas</option>{opts(langs, q.get('idioma',[''])[0])}</select>
<input name="ano" type="number" placeholder="Ano" value="{esc(q.get('ano',[''])[0])}" aria-label="Ano">
<select name="formato" aria-label="Formato"><option value="">Todos os formatos</option>{opts(['PDF','EPUB','TXT','MOBI'], q.get('formato',[''])[0].upper())}</select>
<select name="ordem" aria-label="Ordenar">
<option value="recentes">Mais recentes</option>
<option value="populares" {"selected" if q.get('ordem',[''])[0]=='populares' else ''}>Mais baixados</option>
<option value="titulo" {"selected" if q.get('ordem',[''])[0]=='titulo' else ''}>Título A–Z</option></select>
<button class="btn small" type="submit">Filtrar</button>
<button class="btn small ghost" type="button" onclick="setView('grid')">Grade</button>
<button class="btn small ghost" type="button" onclick="setView('list')">Lista</button>
</form>
<p style="color:var(--muted)">{len(books)} obra(s) encontrada(s)</p>
<div class="grid" id="results">{''.join(book_card(b) for b in books) or '<p class="empty">Nenhum livro com esses filtros.</p>'}</div>
</section>"""
    return layout("Livros", body)

def page_book(conn, slug):
    b = conn.execute(BOOK_SELECT + " WHERE b.slug=?", (slug,)).fetchone()
    if not b: return None
    files = conn.execute("""SELECT bf.format, bf.edition AS bf_edition, f.* FROM book_files bf
        JOIN files f ON f.id=bf.file_id WHERE bf.book_id=? ORDER BY bf.file_id LIMIT 1""", (b["id"],)).fetchall()
    same_author = conn.execute(BOOK_SELECT + " WHERE b.author_id=? AND b.id<>? LIMIT 6",
                               (b["author_id"], b["id"])).fetchall()
    related = conn.execute(BOOK_SELECT + """ WHERE b.id<>? AND EXISTS(
        SELECT 1 FROM book_categories x JOIN book_categories y ON x.category_id=y.category_id
        WHERE x.book_id=b.id AND y.book_id=?) LIMIT 6""", (b["id"], b["id"])).fetchall()
    cover = f"/arquivo/{b['cover_file_id']}" if b["cover_file_id"] else f"/capa/{b['slug']}.svg"
    volumes = conn.execute(BOOK_SELECT + " WHERE b.serie=? ORDER BY b.title", (b["serie"],)).fetchall() if b["serie"] else []
    av = conn.execute("SELECT COALESCE(AVG(nota),0) media, COUNT(*) votos FROM avaliacoes WHERE book_id=?", (b["id"],)).fetchone()
    downloads = "".join(
        f'<p>{f"<strong>{esc(f['bf_edition'])}</strong><br>" if len(files) > 1 and f["bf_edition"] else ""}'
        f'<a class="btn" href="/download/livro/{f["id"]}">↓ Baixar {esc(f["format"])}'
        f' <small>({human_size(f["size"])})</small></a>'
        + (f' <a class="btn ghost" href="/ler/{b["slug"]}">📖 Ler online</a>'
           if f["format"] in ("PDF", "EPUB") else "")
        + (f' <a class="btn ghost" href="/kindle/{b["slug"]}">📱 Versão leve p/ Kindle (&lt;50 MB)</a>'
           if f["format"] == "PDF" and f["size"] > 45 * 1024 * 1024 else "")
        + '</p>' for f in files) \
        or '<p class="notice error">Arquivo indisponível no momento.</p>'
    body = f"""
<article class="detail"><div><img class="cover" src="{cover}" alt="Capa de {esc(b['title'])}"></div>
<div><h1>{esc(b['title'])}</h1>
<p class="byline">por <a href="/autores/{b['author_slug']}">{esc(b['author_name'])}</a></p>
<p>{esc(b['synopsis'])}</p>
<table class="meta">
<tr><td>Gênero</td><td>{esc(b['categories'] or '—')}</td></tr>
<tr><td>Idioma</td><td>{esc(b['language'])}</td></tr>
<tr><td>Ano</td><td>{b['year'] or '—'}</td></tr>
<tr><td>Editora</td><td>{esc(b['publisher'] or '—')}</td></tr>
{f"<tr><td>Edição</td><td>{esc(b['edition'])}</td></tr>" if b['edition'] else ''}
{f"<tr><td>ISBN</td><td>{esc(b['isbn'])}</td></tr>" if b['isbn'] else ''}
<tr><td>No arquivo desde</td><td>{fmt_date(b['created_at'])}</td></tr>
<tr><td>Downloads</td><td>{b['downloads']}</td></tr><tr><td>Leituras no site</td><td>{b['reads']}</td></tr></table>
{downloads}
<div class="avaliacao"><span id="av-media">{f"★ {av['media']:.1f} ({av['votos']} voto{'s' if av['votos'] != 1 else ''})" if av['votos'] else "Ainda sem avaliação"}</span><span class="estrelas">{''.join('<button type=button data-nota=%d>★</button>' % n for n in range(1,6))}</span></div>
<script>document.querySelectorAll('.estrelas button').forEach(function(btn){{btn.onclick=async function(){{var r=await fetch('/avaliar/{b["id"]}',{{method:'POST',headers:{{'Content-Type':'application/x-www-form-urlencoded'}},body:'nota='+btn.dataset.nota}});var d=await r.json();document.getElementById('av-media').textContent='★ '+d.media.toFixed(1)+' ('+d.votos+(d.votos===1?' voto)':' votos)');document.querySelectorAll('.estrelas button').forEach(function(b2,i){{b2.classList.toggle('on',i<btn.dataset.nota)}});}};}});</script>
{('<h2 style="margin-top:36px">Série: '+esc(b['serie'])+'</h2><div class="grid">'+''.join(book_card(v) for v in volumes)+'</div>') if len(volumes)>1 else ''}
<p style="color:var(--muted);font-size:.9rem">Download livre, sem login.
<a href="/denunciar/livro/{b['id']}" style="color:var(--accent)">Denunciar esta publicação</a></p>
</div></article>
{('<section><h2>Mais de ' + esc(b['author_name']) + '</h2><div class="grid">' +
  ''.join(book_card(x) for x in same_author) + '</div></section>') if same_author else ''}
{('<section><h2>Livros relacionados</h2><div class="grid">' +
  ''.join(book_card(x) for x in related) + '</div></section>') if related else ''}"""
    return layout(b["title"], body, b["synopsis"][:180])

def page_authors(conn):
    authors = conn.execute("""SELECT a.*, COUNT(b.id) n FROM authors a
        JOIN books b ON b.author_id=a.id GROUP BY a.id ORDER BY a.name""").fetchall()
    body = f"""<section><h2>Autores</h2><div class="grid">
{''.join(f'''<article class="card"><div class="body">
<h3><a href="/autores/{a['slug']}">{esc(a['name'])}</a></h3>
<div class="meta">{esc(a['nationality'] or '')}<br>{a['n']} obra(s) no arquivo</div>
</div></article>''' for a in authors) or '<p class="empty">Nenhum autor ainda.</p>'}
</div></section>"""
    return layout("Autores", body)


def page_reader(conn, slug):
    b = conn.execute(BOOK_SELECT + " WHERE b.slug=?", (slug,)).fetchone()
    if not b: return None
    f = conn.execute("""SELECT f.*, bf.format bf_format FROM book_files bf JOIN files f ON f.id=bf.file_id
        WHERE bf.book_id=? AND bf.format IN ('PDF','EPUB')
        ORDER BY CASE bf.format WHEN 'PDF' THEN 0 ELSE 1 END LIMIT 1""", (b["id"],)).fetchone()
    if not f: return None
    conn.execute("UPDATE books SET reads=reads+1 WHERE id=?", (b["id"],)); conn.commit()
    body = f"""<section class="reader">
<div class="reader-bar">
<a class="btn small ghost" href="/livros/{b['slug']}">← Voltar</a>
<strong class="reader-title">{esc(b['title'])}</strong>
<span class="reader-nav">
<button class="btn small ghost" id="prev">‹ Anterior</button>
<span id="pagenum">…</span>
<button class="btn small ghost" id="next">Próxima ›</button>
<button class="btn small ghost" id="zoom">Zoom</button>
<button class="btn small ghost" id="noturno">🌙</button>
<button class="btn small ghost" id="papel">📖 Papel</button>
<button class="btn small ghost" id="tela-cheia">⛶ Tela cheia</button>
<input id="irpagina" type="number" min="1" placeholder="pág." style="width:64px">
<input id="busca" type="search" placeholder="buscar no texto…" style="width:150px">
<button class="btn small ghost" id="busca-btn">Buscar</button>
</span></div>
<div class="reader-progress"><div id="bar"></div></div>
<div class="reader-stage" id="stage"><p class="muted" id="loading">Carregando a primeira página…</p>
</div>
<p class="muted reader-dica" style="text-align:center">Toque nas bordas, arraste pro lado ou use as setas do teclado pra passar de página.</p>
</section>
<script src="/static/pdf.min.js"></script>
<script>
pdfjsLib.GlobalWorkerOptions.workerSrc =
  "/static/pdf.worker.min.js";
const slug = {json.dumps(slug)};
let pdf = null, atual = parseInt(localStorage.getItem("leitura-" + slug) || "1"), zoom = 1;
const stage = document.getElementById("stage");
const cache = {{}};  // pagina -> canvas ja renderizado
async function renderizar(n) {{
  if (cache[n]) return cache[n];
  const page = await pdf.getPage(n);
  const base = page.getViewport({{scale: 1}});
  const cheia = !!document.fullscreenElement;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const largura = cheia
    ? Math.min(window.innerWidth, window.innerHeight * base.width / base.height) * zoom
    : Math.min(stage.clientWidth - 8, 760) * zoom;
  const escala = (largura / base.width) * dpr;
  const vp = page.getViewport({{scale: escala}});
  const c = document.createElement("canvas");
  c.width = vp.width; c.height = vp.height;
  c.style.width = (vp.width / dpr) + "px";
  c.style.maxWidth = "100%"; c.style.height = "auto";
  c.style.boxShadow = "0 4px 24px rgba(0,0,0,.45)";
  await page.render({{canvasContext: c.getContext("2d"), viewport: vp}}).promise;
  cache[n] = c;
  return c;
}}
let mostrando = 0;
async function mostrar(n) {{
  if (!pdf) return;
  atual = Math.min(Math.max(1, n), pdf.numPages);
  const meu = ++mostrando;
  const c = await renderizar(atual);
  if (meu !== mostrando) return;  // ja pediu outra pagina
  const velho = stage.querySelector("canvas");
  if (velho !== c) {{ if (velho) velho.remove(); stage.appendChild(c); }}
  document.getElementById("loading").style.display = "none";
  document.getElementById("pagenum").textContent = atual + " / " + pdf.numPages;
  document.getElementById("bar").style.width = (atual / pdf.numPages * 100) + "%";
  localStorage.setItem("leitura-" + slug, atual);
  localStorage.setItem("titulo-" + slug, {json.dumps(b["title"])});
  window.scrollTo({{top: 0}});
  // pre-renderiza as proximas 2 e a anterior, sem travar a tela
  [atual + 1, atual + 2, atual - 1].forEach(k => {{
    if (k >= 1 && k <= pdf.numPages && !cache[k])
      (window.requestIdleCallback || setTimeout)(() => renderizar(k).catch(() => {{}}));
  }});
  // limpa cache longe da pagina atual
  Object.keys(cache).forEach(k => {{ if (Math.abs(k - atual) > 4) delete cache[k]; }});
}}
pdfjsLib.getDocument({{url: "{'/ler-epub/' + b['slug'] if f['bf_format'] == 'EPUB' else '/ler-arquivo/' + str(f['id'])}", rangeChunkSize: 131072}}).promise
  .then(d => {{ pdf = d; mostrar(atual); }})
  .catch(() => {{ document.getElementById("loading").textContent =
    "Não consegui abrir o leitor. Tente baixar o PDF na página do livro."; }});
document.getElementById("prev").onclick = () => mostrar(atual - 1);
document.getElementById("next").onclick = () => mostrar(atual + 1);
const MODOS_PAPEL = ["", "sepia(0.55) contrast(0.92) brightness(1.04)",
  "grayscale(1) contrast(1.12) brightness(1.03)"];
let modoPapel = parseInt(localStorage.getItem("leitura-papel") || "0");
function aplicarPapel() {{
  const c = stage.querySelector("canvas");
  stage.style.background = modoPapel ? "#f4ecd8" : "";
  stage.style.padding = modoPapel ? "18px 0" : "";
  if (c) c.style.filter = document.body.classList.contains("leitura-noturna")
    ? "invert(0.92) hue-rotate(180deg)" : MODOS_PAPEL[modoPapel];
  document.getElementById("papel").textContent =
    ["📖 Papel", "📖 Sépia", "📖 E-ink"][modoPapel];
}}
document.getElementById("tela-cheia").onclick = () => {{
  const sec = document.querySelector(".reader");
  if (document.fullscreenElement) document.exitFullscreen();
  else if (sec.requestFullscreen) sec.requestFullscreen();
  document.getElementById("tela-cheia").textContent =
    document.fullscreenElement ? "⛶ Tela cheia" : "✕ Sair";
}};
document.addEventListener("fullscreenchange", () => {{
  Object.keys(cache).forEach(k => delete cache[k]);
  setTimeout(() => mostrar(atual), 150);
}});
document.getElementById("papel").onclick = () => {{
  modoPapel = (modoPapel + 1) % 3;
  localStorage.setItem("leitura-papel", modoPapel);
  aplicarPapel();
}};
document.getElementById("noturno").onclick = () => {{
  const on = document.body.classList.toggle("leitura-noturna");
  const c = stage.querySelector("canvas");
  aplicarPapel();
}};
const _mostrarOrig = mostrar;
mostrar = async n => {{ await _mostrarOrig(n);
  const c = stage.querySelector("canvas");
  aplicarPapel(); }};
document.getElementById("irpagina").addEventListener("change", e => {{
  const n = parseInt(e.target.value); if (n) mostrar(n); }});
document.getElementById("busca-btn").onclick = async () => {{
  const termo = document.getElementById("busca").value.trim().toLowerCase();
  if (!termo || !pdf) return;
  const btn = document.getElementById("busca-btn"); btn.textContent = "…";
  for (let i = 1; i <= pdf.numPages; i++) {{
    const pg = await pdf.getPage(i);
    const tc = await pg.getTextContent();
    if (tc.items.map(it => it.str).join(" ").toLowerCase().includes(termo)) {{
      btn.textContent = "Buscar"; mostrar(i); return; }}
  }}
  btn.textContent = "Buscar";
  alert("Não achei esse termo neste livro (pode ser PDF só de imagem).");
}};
document.getElementById("zoom").onclick = () => {{
  zoom = zoom >= 2 ? 1 : zoom + 0.5;
  Object.keys(cache).forEach(k => delete cache[k]); mostrar(atual);
}};
document.addEventListener("keydown", e => {{
  if (e.key === "ArrowRight" || e.key === " ") mostrar(atual + 1);
  if (e.key === "ArrowLeft") mostrar(atual - 1);
}});
let x0 = null, escala = 1, panX = 0, panY = 0, pinca0 = 0, escala0 = 1, pan0 = null;
function aplicarTransform() {{
  const c = stage.querySelector("canvas");
  if (c) c.style.transform = "translate(" + panX + "px," + panY + "px) scale(" + escala + ")";
}}
function resetZoom() {{ escala = 1; panX = 0; panY = 0; aplicarTransform(); }}
const _mostrarZoom = mostrar;
mostrar = async n => {{ resetZoom(); await _mostrarZoom(n); aplicarTransform(); }};
stage.addEventListener("touchstart", e => {{
  if (e.touches.length === 2) {{
    pinca0 = Math.hypot(e.touches[0].clientX - e.touches[1].clientX,
                        e.touches[0].clientY - e.touches[1].clientY);
    escala0 = escala;
  }} else if (e.touches.length === 1) {{
    x0 = e.touches[0].clientX;
    pan0 = {{x: e.touches[0].clientX - panX, y: e.touches[0].clientY - panY}};
  }}
}}, {{passive: true}});
stage.addEventListener("touchmove", e => {{
  if (e.touches.length === 2 && pinca0) {{
    const d = Math.hypot(e.touches[0].clientX - e.touches[1].clientX,
                         e.touches[0].clientY - e.touches[1].clientY);
    escala = Math.min(4, Math.max(1, escala0 * d / pinca0));
    if (escala === 1) {{ panX = 0; panY = 0; }}
    aplicarTransform();
  }} else if (e.touches.length === 1 && escala > 1 && pan0) {{
    panX = e.touches[0].clientX - pan0.x;
    panY = e.touches[0].clientY - pan0.y;
    aplicarTransform();
  }}
}}, {{passive: true}});
stage.addEventListener("touchend", e => {{
  if (e.touches.length) return;
  pinca0 = 0;
  if (x0 === null || escala > 1) {{ x0 = null; return; }}
  const dx = e.changedTouches[0].clientX - x0; x0 = null;
  if (Math.abs(dx) > 50) mostrar(atual + (dx < 0 ? 1 : -1));
}}, {{passive: true}});
stage.addEventListener("dblclick", () => {{
  escala = escala > 1 ? 1 : 2; if (escala === 1) {{ panX = 0; panY = 0; }}
  aplicarTransform();
}});
stage.addEventListener("click", e => {{
  const r = stage.getBoundingClientRect(), x = e.clientX - r.left;
  if (x < r.width * 0.25) mostrar(atual - 1);
  else if (x > r.width * 0.75) mostrar(atual + 1);
}});
</script>"""
    return layout("Ler: " + b["title"], body)

def page_author(conn, slug):
    a = conn.execute("SELECT * FROM authors WHERE slug=?", (slug,)).fetchone()
    if not a: return None
    books = conn.execute(BOOK_SELECT + " WHERE b.author_id=? ORDER BY b.year, b.title", (a["id"],)).fetchall()
    photo = f'<img class="cover" src="/arquivo/{a["photo_file_id"]}" alt="Foto de {esc(a["name"])}">' \
        if a["photo_file_id"] else f'<img class="cover" src="/capa/{a["slug"]}.svg" alt="">'
    body = f"""
<article class="detail"><div>{photo}</div><div>
<h1>{esc(a['name'])}</h1>
<p class="byline">{esc(a['nationality'] or '')} · {len(books)} obra(s) no Partedemin Archiver</p>
<p>{esc(a['bio'] or 'Biografia ainda não cadastrada.')}</p></div></article>
<section><h2>Obras de {esc(a['name'])}</h2>
<div class="grid">{''.join(book_card(b) for b in books) or '<p class="empty">Nenhuma obra cadastrada.</p>'}</div></section>"""
    return layout(a["name"], body, a["bio"][:180] or f"Obras de {a['name']} no Partedemin Archiver.")

def page_podcasts(conn):
    pods = conn.execute("""SELECT p.*, COUNT(e.id) episodes FROM podcasts p
        LEFT JOIN podcast_episodes e ON e.podcast_id=p.id
        GROUP BY p.id ORDER BY p.created_at DESC""").fetchall()
    body = f"""<section><h2>Podcasts</h2>
<p><a class="btn" href="/contribuir/podcast">Publicar um podcast</a></p>
<div class="grid">{''.join(podcast_card(p) for p in pods) or
 '<p class="empty">Nenhum podcast ainda. Publique o primeiro.</p>'}</div></section>"""
    return layout("Podcasts", body)

def page_podcast(conn, slug):
    p = conn.execute("SELECT * FROM podcasts WHERE slug=?", (slug,)).fetchone()
    if not p: return None
    eps = conn.execute("SELECT * FROM podcast_episodes WHERE podcast_id=? ORDER BY created_at DESC",
                       (p["id"],)).fetchall()
    cover = f"/arquivo/{p['cover_file_id']}" if p["cover_file_id"] else f"/capa/{p['slug']}.svg"
    players = []
    for e in eps:
        src = f"/arquivo/{e['audio_file_id']}" if e["audio_file_id"] else e["external_url"]
        players.append(f"""<div class="player"><h3 style="margin:0">{esc(e['title'])}</h3>
<p style="color:var(--muted)">{esc(e['description'])}
{f" · Duração: {esc(e['duration'])}" if e['duration'] else ''} · {fmt_date(e['created_at'])}</p>
<audio id="ep-{e['id']}" controls preload="metadata" src="{esc(src)}"></audio>
<div class="speeds">
<button data-seek="-15" data-target="ep-{e['id']}">−15s</button>
<button data-seek="15" data-target="ep-{e['id']}">+15s</button>
{''.join(f'<button data-speed="{s}" data-target="ep-{e["id"]}">{s}×</button>' for s in ("0.75","1","1.25","1.5","2"))}
{f'<a class="chip" href="/download/episodio/{e["audio_file_id"]}">↓ Baixar áudio</a>' if e['audio_file_id'] else ''}
</div></div>""")
    body = f"""
<article class="detail"><div><img class="cover" src="{cover}" alt="Capa de {esc(p['title'])}"></div>
<div><h1>{esc(p['title'])}</h1>
<p class="byline">{esc(p['program'] or '')} · por {esc(p['creator'])}</p>
<p>{esc(p['description'])}</p>
<table class="meta"><tr><td>Categoria</td><td>{esc(p['category'] or '—')}</td></tr>
<tr><td>Idioma</td><td>{esc(p['language'])}</td></tr>
<tr><td>Episódios</td><td>{len(eps)}</td></tr></table>
<p style="color:var(--muted);font-size:.9rem">
<a href="/denunciar/podcast/{p['id']}" style="color:var(--accent)">Denunciar esta publicação</a></p>
</div></article>
<section><h2>Episódios</h2>{''.join(players) or '<p class="empty">Nenhum episódio.</p>'}</section>"""
    return layout(p["title"], body, p["description"][:180])

def search_all(conn, term, order="relevancia"):
    t = f"%{term}%"
    books = conn.execute(BOOK_SELECT + """ WHERE b.title LIKE ? OR a.name LIKE ?
        OR b.synopsis LIKE ? OR b.publisher LIKE ?
        OR EXISTS(SELECT 1 FROM book_categories bc JOIN categories c ON c.id=bc.category_id
                  WHERE bc.book_id=b.id AND c.name LIKE ?)""",
        (t, t, t, t, t)).fetchall()
    if not books and len(term) >= 3:  # tolerância a erro de digitação
        all_books = conn.execute(BOOK_SELECT).fetchall()
        nt = norm(term)
        books = [b for b in all_books
                 if SequenceMatcher(None, nt, norm(b["title"])).ratio() > .62
                 or SequenceMatcher(None, nt, norm(b["author_name"])).ratio() > .62]
    authors = conn.execute("""SELECT a.*, COUNT(b.id) n FROM authors a
        LEFT JOIN books b ON b.author_id=a.id WHERE a.name LIKE ?
        GROUP BY a.id""", (t,)).fetchall()
    pods = conn.execute("""SELECT p.*, COUNT(e.id) episodes FROM podcasts p
        LEFT JOIN podcast_episodes e ON e.podcast_id=p.id
        WHERE p.title LIKE ? OR p.creator LIKE ? OR p.program LIKE ? OR p.description LIKE ?
        GROUP BY p.id""", (t, t, t, t)).fetchall()
    if order == "data":
        books = sorted(books, key=lambda b: -b["created_at"])
    elif order == "popularidade":
        books = sorted(books, key=lambda b: -b["downloads"])
    else:
        nt = norm(term)
        books = sorted(books, key=lambda b: -max(
            SequenceMatcher(None, nt, norm(b["title"])).ratio(),
            SequenceMatcher(None, nt, norm(b["author_name"])).ratio()))
    return books, authors, pods

def page_search(conn, q):
    term = q.get("q", [""])[0].strip()
    order = q.get("ordem", ["relevancia"])[0]
    books, authors, pods = search_all(conn, term, order) if term else ([], [], [])
    body = f"""<section><h2>Busca</h2>
<form class="filters" method="get" action="/busca">
<input name="q" value="{esc(term)}" placeholder="Título, autor, gênero, editora, podcast…" aria-label="Termo de busca">
<select name="ordem" aria-label="Ordenar">
<option value="relevancia">Relevância</option>
<option value="data" {"selected" if order=='data' else ''}>Mais recentes</option>
<option value="popularidade" {"selected" if order=='popularidade' else ''}>Popularidade</option></select>
<button class="btn small" type="submit">Buscar</button></form>
{'' if term else '<p class="empty">Digite algo para pesquisar em todo o acervo.</p>'}
{('<h2>Autores</h2><div class="chips">' + ''.join(
    f'<a class="chip" href="/autores/{a["slug"]}">{esc(a["name"])} · {a["n"]} obra(s)</a>'
    for a in authors) + '</div>') if authors else ''}
{('<h2 style="margin-top:30px">Livros (' + str(len(books)) + ')</h2><div class="grid">' +
  ''.join(book_card(b) for b in books) + '</div>') if books else
  ('<p class="empty">Nenhum livro encontrado para “' + esc(term) + '”.</p>' if term else '')}
{('<h2 style="margin-top:30px">Podcasts</h2><div class="grid">' +
  ''.join(podcast_card(p) for p in pods) + '</div>') if pods else ''}
</section>"""
    return layout(f"Busca: {term}" if term else "Busca", body)

SCRIPT_BUSCA = """
<script>
(function(){
 var title=document.getElementById('title'),box=document.getElementById('resultados-busca'),
 btn=document.getElementById('btn-buscar'),timer=null,last='';
 var GENEROS={'fantasy':'Fantasia','science fiction':'Ficção','horror':'Terror','romance':'Romance',
  'mystery':'Mistério','thriller':'Suspense','philosophy':'Filosofia','history':'História',
  'science':'Ciência','psychology':'Psicologia','poetry':'Poesia','biography':'Biografias',
  'comics':'HQ','manga':'Mangá','graphic novel':'HQ','technology':'Tecnologia','education':'Educação'};
 function esc(t){var d=document.createElement('div');d.textContent=t||'';return d.innerHTML}
 function escolher(it){
  var vol=title.value.match(/(volume|vol\.?|tomo)\s*\d+/i);
  title.value=it.title+((vol&&!/volume|vol\.|tomo/i.test(it.title))?' - '+vol[0].replace(/^vol\.?/i,'Volume'):'');
  if(it.author)document.getElementById('author').value=it.author;
  if(it.year)document.getElementById('year').value=it.year;
  if(it.synopsis)document.getElementById('synopsis').value=it.synopsis;
  if(it.isbn)document.getElementById('isbn').value=it.isbn;
  if(it.publisher)document.getElementById('publisher').value=it.publisher;
  if(it.language)document.getElementById('language').value=it.language;
  document.getElementById('cover_url').value=it.cover||'';
  var subs=(it.subjects||[]).join(' ').toLowerCase();
  for(var k in GENEROS){if(subs.indexOf(k)>=0){
    var sel=document.getElementById('category');
    for(var j=0;j<sel.options.length;j++)if(sel.options[j].text===GENEROS[k])sel.selectedIndex=j;
    break}}
  box.innerHTML='<p style="color:var(--ok,#6BCB9B);font-size:14px">Preenchido automaticamente'
   +(it.cover?' com capa':'')+' ✓ Confira e ajuste o que quiser.</p>';
 }
 function buscar(auto){
  var q=title.value.trim(); if(q.length<3||q===last)return; last=q;
  box.innerHTML='<p style="color:var(--muted);font-size:14px">Buscando capa e dados…</p>';
  fetch('/api/buscar-livro?q='+encodeURIComponent(q)).then(function(r){return r.json()})
  .then(function(items){
   if(!items.length){box.innerHTML='<p style="color:var(--muted);font-size:14px">Nada encontrado — preencha manualmente, sem problema.</p>';return}
   if(auto&&items[0]&&(items[0].score||0)>=1.2){escolher(items[0]);return}
   box.innerHTML='<p style="color:var(--muted);font-size:14px;margin:10px 0 6px">Achamos estes — toque num para preencher tudo:</p>'+
    items.map(function(it,i){
     return '<button type="button" data-i="'+i+'" style="display:flex;gap:12px;align-items:center;width:100%;text-align:left;background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:8px;margin-bottom:8px;color:var(--text);cursor:pointer">'+
     (it.cover?'<img src="'+esc(it.cover)+'" alt="" style="width:44px;height:64px;object-fit:cover;border-radius:4px">':'<span style="width:44px;height:64px;background:var(--line);border-radius:4px"></span>')+
     '<span><strong>'+esc(it.title)+'</strong><br><small style="color:var(--muted)">'+esc(it.author)
     +(it.year?' · '+it.year:'')+(it.fonte?' · '+esc(it.fonte):'')+'</small></span></button>'}).join('');
   box.querySelectorAll('button[data-i]').forEach(function(b){
    b.onclick=function(){escolher(items[+b.dataset.i])}});
  }).catch(function(){box.innerHTML=''});
 }
 btn.onclick=function(){last='';buscar(false)};
 title.addEventListener('input',function(){clearTimeout(timer);
  timer=setTimeout(function(){buscar(false)},900)});
 function limparNome(n){return n.replace(/\.(pdf|epub|txt|mobi|zip|cbr|cbz)$/i,'')
  .replace(/[_]+/g,' ').replace(/\s*-\s*/g,' - ').replace(/\s+/g,' ').trim()}
 var bf=document.getElementById('bookfile');
 if(bf)bf.addEventListener('change',function(){
  if(!bf.files.length)return;
  var nome=limparNome(bf.files[0].name);
  if(nome){title.value=nome;last='';buscar(true)}});
 if(title.value.trim().length>=3){last='';setTimeout(function(){buscar(true)},400)}
})();
</script>"""


def page_converter(msg="", error=False, resultado=None, separados=None):
    bloco = ""
    if separados:
        base, autor_sep, itens = separados
        linhas = "".join(
            f'<p>📚 <strong>{esc(t)}</strong> ({human_size(sz)}) '
            f'<a href="/converter/baixar/{tk}">baixar PDF</a></p>' for tk, t, sz in itens)
        tokens = ",".join(tk for tk, _t, _sz in itens)
        bloco = f"""<div class="notice ok">Achei <strong>{len(itens)} livros</strong> dentro desse EPUB
        ({esc(base)}{" · " + esc(autor_sep) if autor_sep else ""}). Separei todos:</div>
        {linhas}
        <form method="post" action="/converter/publicar-separados">
        <input type="hidden" name="tokens" value="{tokens}">
        <button class="btn" type="submit">Enviar todos para a biblioteca como série →</button></form>"""
    if resultado:
        token, nome, paginas, tamanho = resultado
        bloco = f"""<div class="notice ok">Convertido! <strong>{esc(nome)}</strong> —
{paginas} páginas, {human_size(tamanho)}.</div>
<p><a class="btn" href="/converter/baixar/{token}">↓ Baixar o PDF</a>
<a class="btn ghost" href="/converter/ler/{token}" target="_blank">📖 Ler agora</a></p>
<p><a class="btn" href="/contribuir?convertido={token}">Enviar para a biblioteca →</a></p>
<p style="color:var(--muted);font-size:14px">O arquivo convertido fica guardado por 24 horas.
Ao enviar para a biblioteca, o título já vem preenchido e a busca inteligente completa
capa, autor e sinopse.</p>"""
    body = f"""<section><h2>Converter CBR/CBZ/EPUB para PDF</h2>
<p style="color:var(--muted);max-width:680px">Tem uma HQ ou mangá em <strong>.cbr</strong> ou
<strong>.cbz</strong>? A gente transforma em PDF aqui mesmo, sem instalar nada.
Depois você pode baixar, ler na hora ou enviar direto para a biblioteca.</p>
{f'<div class="notice {"error" if error else "ok"}">{esc(msg)}</div>' if msg else ''}
{bloco}
<form class="form" id="form-converter" method="post" action="/converter" enctype="multipart/form-data">
<label for="hqfile">Arquivo CBR, CBZ ou EPUB * (até 500 MB)</label>
<input id="hqfile" name="hqfile" type="file" accept="*/*" required>
<div id="conv-prog" style="display:none;margin:14px 0">
<div style="background:#26282f;border-radius:8px;height:22px;overflow:hidden">
<div id="conv-barra" style="background:#9B83FF;height:100%;width:0%;transition:width .2s"></div></div>
<p id="conv-texto" style="margin:8px 0 0;font-size:15px"></p></div>
<button class="btn" type="submit">Converter para PDF</button>
</form>
<script>
document.getElementById('form-converter').addEventListener('submit',function(e){{
  e.preventDefault();
  var f=e.target, arq=document.getElementById('hqfile').files[0];
  if(!arq){{f.submit();return;}}
  var prog=document.getElementById('conv-prog'),barra=document.getElementById('conv-barra'),
      txt=document.getElementById('conv-texto');
  prog.style.display='block';
  var total=(arq.size/1048576).toFixed(1);
  var xhr=new XMLHttpRequest();
  xhr.open('POST','/converter');
  xhr.upload.onprogress=function(ev){{
    if(!ev.lengthComputable)return;
    var mb=(ev.loaded/1048576).toFixed(1), pct=Math.round(ev.loaded/ev.total*100);
    barra.style.width=pct+'%';
    txt.textContent=mb+' MB de '+total+' MB carregando… '+pct+'%';
    if(pct>=100)txt.textContent='Enviado! Convertendo no servidor… 📚';
  }};
  xhr.onload=function(){{document.open();document.write(xhr.responseText);document.close();}};
  xhr.onerror=function(){{txt.textContent='Falhou a conexão, tenta de novo.';}};
  xhr.send(new FormData(f));
}});
</script>
<p style="color:var(--muted);font-size:14px;margin-top:20px">Dica: no Enviar obra também
aceitamos CBR/CBZ direto — a conversão acontece sozinha na hora de publicar.</p>
</section>"""
    return layout("Converter CBR para PDF", body)

def page_contribute(conn, msg="", error=False, convertido="", titulo=""):
    cats = [r["name"] for r in conn.execute("SELECT name FROM categories ORDER BY name")]
    body = f"""<section><h2>Enviar uma obra para o arquivo</h2>
<p style="color:var(--muted);max-width:680px">Sem conta, sem fila de aprovação:
preencheu, publicou. Só envie obras em domínio público ou sob licença que
permita a distribuição gratuita.</p>
{f'<div class="notice {"error" if error else "ok"}">{esc(msg)}</div>' if msg else ''}
<form class="form" method="post" action="/contribuir" enctype="multipart/form-data">
<label for="title">Título da obra *</label>
<div style="display:flex;gap:8px"><input id="title" name="title" required maxlength="200" style="flex:1" value="{esc(titulo)}" placeholder="Escreva o título e a gente busca capa, autor e sinopse">
<button class="btn ghost" type="button" id="btn-buscar" style="white-space:nowrap">Buscar dados</button></div>
<div id="resultados-busca"></div>
<input type="hidden" id="cover_url" name="cover_url">
{f'<input type="hidden" name="convertido" value="{esc(convertido)}">' if convertido else ''}{f'<div class="notice ok">Arquivo convertido anexado: <strong>{esc(titulo)}.pdf</strong> — é só completar os dados (a busca inteligente ajuda) e publicar.</div>' if convertido else ''}
<label for="author">Nome completo do autor *</label><input id="author" name="author" required maxlength="120">
<div class="row"><div><label for="category">Gênero literário *</label>
<select id="category" name="category" required>
{''.join(f'<option>{esc(c)}</option>' for c in cats)}</select></div>
<div><label for="language">Idioma</label><input id="language" name="language" value="Português"></div></div>
<label for="synopsis">Sinopse</label><textarea id="synopsis" name="synopsis" rows="5" maxlength="4000"></textarea>
<div class="row"><div><label for="year">Ano de publicação</label>
<input id="year" name="year" type="number" min="0" max="2100"></div>
<div><label for="publisher">Editora (opcional)</label><input id="publisher" name="publisher"></div></div>
<div class="row"><div><label for="edition">Número de edição (opcional)</label><input id="edition" name="edition"></div>
<div><label for="serie">Série / coleção (opcional, ex.: Lobo Solitário)</label><input id="serie" name="serie"></div>
<div><label for="isbn">ISBN (opcional)</label><input id="isbn" name="isbn"></div></div>
<label for="cover">Capa (JPG/PNG/WEBP, opcional — geramos uma se não enviar)</label>
<input id="cover" name="cover" type="file" accept=".jpg,.jpeg,.png,.webp">
{f'<label>Arquivo do livro</label><input type="text" value="{esc(titulo)}.pdf — já anexado pelo conversor ✓" disabled style="opacity:.65">' if convertido else '<label for="bookfile">Arquivo do livro * (PDF, EPUB, TXT, MOBI, ZIP, CBR ou CBZ, até 1 GB)</label><input id="bookfile" name="bookfile" type="file" accept="*/*" multiple required><small class="muted">Pode selecionar vários arquivos do mesmo livro (edições diferentes) — o primeiro vira a edição principal e os outros aparecem como edições alternativas.</small>'}
<label class="check"><input type="checkbox" name="declaration" required>
<span>Declaro que possuo autorização ou que esta obra está em domínio público
ou sob licença que permite a distribuição gratuita.</span></label>
<button class="btn" type="submit">Publicar na biblioteca</button>
</form>

<p style="margin-top:28px">Quer publicar áudio? <a href="/contribuir/podcast" style="color:var(--accent)">Enviar um podcast →</a></p>
</section>"""
    return layout("Enviar uma obra", body + SCRIPT_BUSCA)

def page_contribute_podcast(msg="", error=False):
    body = f"""<section><h2>Publicar um podcast</h2>
<p style="color:var(--muted)">Sem conta. O episódio entra direto no catálogo com player integrado.</p>
{f'<div class="notice {"error" if error else "ok"}">{esc(msg)}</div>' if msg else ''}
<form class="form" method="post" action="/contribuir/podcast" enctype="multipart/form-data">
<label for="title">Título do episódio *</label><input id="title" name="title" required maxlength="200">
<label for="program">Nome do programa *</label><input id="program" name="program" required maxlength="160">
<label for="creator">Criador *</label><input id="creator" name="creator" required maxlength="120">
<label for="description">Descrição</label><textarea id="description" name="description" rows="4" maxlength="3000"></textarea>
<div class="row"><div><label for="category">Categoria</label><input id="category" name="category" placeholder="Ex.: História, Cultura…"></div>
<div><label for="language">Idioma</label><input id="language" name="language" value="Português"></div></div>
<div class="row"><div><label for="duration">Duração (ex.: 42 min)</label><input id="duration" name="duration"></div>
<div><label for="external_url">Ou link autorizado do áudio</label><input id="external_url" name="external_url" type="url" placeholder="https://…"></div></div>
<label for="cover">Capa (opcional)</label><input id="cover" name="cover" type="file" accept=".jpg,.jpeg,.png,.webp">
<label for="audiofile">Arquivo de áudio (MP3, OGG, WAV ou M4A, até 500 MB)</label>
<input id="audiofile" name="audiofile" type="file" accept=".mp3,.ogg,.wav,.m4a">
<label class="check"><input type="checkbox" name="declaration" required>
<span>Declaro que possuo autorização para distribuir este áudio gratuitamente.</span></label>
<button class="btn" type="submit">Publicar podcast</button></form></section>"""
    return layout("Publicar um podcast", body)

def page_report(target_type, target_id, msg=""):
    body = f"""<section><h2>Denunciar publicação</h2>
{f'<div class="notice ok">{esc(msg)}</div>' if msg else ''}
<p style="color:var(--muted)">Sem conta. O administrador revisa e remove
conteúdo sem autorização.</p>
<form class="form" method="post" action="/denunciar/{target_type}/{target_id}">
<label for="reason">Motivo *</label>
<textarea id="reason" name="reason" rows="4" required maxlength="2000"
placeholder="Ex.: obra protegida por direitos autorais, sem autorização de distribuição."></textarea>
<label for="contact">Contato (opcional)</label><input id="contact" name="contact">
<button class="btn" type="submit" style="margin-top:18px">Enviar denúncia</button>
</form></section>"""
    return layout("Denunciar publicação", body)

# ---------------------------------------------------------------- admin
def session_cookie(username):
    exp = str(int(time.time()) + 8 * 3600)
    payload = f"{username}.{exp}"
    sig = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"
def valid_session(value):
    try:
        username, exp, sig = value.rsplit(".", 2)
        payload = f"{username}.{exp}"
        good = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except Exception:
        return False
def csrf_token(session_value):
    return hmac.new(SECRET.encode(), ("csrf:" + session_value).encode(), hashlib.sha256).hexdigest()[:32]

def page_admin_login(msg=""):
    body = f"""<section><h2>Administração</h2>
{f'<div class="notice error">{esc(msg)}</div>' if msg else ''}
<form class="form" method="post" action="/admin/login" style="max-width:420px">
<label for="username">Usuário</label><input id="username" name="username" required autocomplete="username">
<label for="password">Senha</label><input id="password" name="password" type="password" required autocomplete="current-password">
<button class="btn" type="submit" style="margin-top:18px">Entrar</button></form></section>"""
    return layout("Administração", body)

def page_admin(conn, csrf, msg=""):
    visitas_total = conn.execute("SELECT COALESCE(SUM(total),0) c FROM visitas").fetchone()["c"]
    visitas_hoje = conn.execute("SELECT COALESCE(total,0) c FROM visitas WHERE dia=?",
                                (time.strftime("%Y-%m-%d"),)).fetchone()
    visitas_hoje = visitas_hoje["c"] if visitas_hoje else 0
    def _top(col):
        try:
            return conn.execute(f"SELECT {col} k, SUM(total) c FROM acessos "
                                f"GROUP BY {col} ORDER BY c DESC LIMIT 8").fetchall()
        except Exception:
            return []
    def _lista(titulo, linhas):
        if not linhas: return ""
        itens = " · ".join(f"{esc(r['k'])}: <strong>{r['c']}</strong>" for r in linhas)
        return f'<p class="muted">{titulo}: {itens}</p>'
    stats_acessos = (_lista("De onde vêm", _top("origem")) +
                     _lista("Países", _top("pais")) +
                     _lista("Aparelho", _top("aparelho")))
    leituras_total = conn.execute("SELECT COALESCE(SUM(reads),0) c FROM books").fetchone()["c"]
    downloads_total = conn.execute("SELECT COALESCE(SUM(downloads),0) c FROM books").fetchone()["c"]
    books = conn.execute(BOOK_SELECT + " ORDER BY b.created_at DESC").fetchall()
    pods = conn.execute("""SELECT p.*, COUNT(e.id) episodes FROM podcasts p
        LEFT JOIN podcast_episodes e ON e.podcast_id=p.id GROUP BY p.id
        ORDER BY p.created_at DESC""").fetchall()
    reports = conn.execute("SELECT * FROM reports ORDER BY created_at DESC").fetchall()
    def del_form(action, label="Excluir"):
        return (f'<form method="post" action="{action}" '
                f'onsubmit="return confirm(\'Excluir de vez, incluindo arquivos?\')">'
                f'<input type="hidden" name="csrf" value="{csrf}">'
                f'<button class="btn small danger" type="submit">{label}</button></form>')
    body = f"""<section><h2>Painel administrativo</h2>
{f'<div class="notice ok">{esc(msg)}</div>' if msg else ''}
{stats_html(conn)}
<p class="muted">Acessos ao site: <strong>{visitas_total}</strong> no total · {visitas_hoje} hoje · Leituras online: <strong>{leituras_total}</strong> · Downloads: <strong>{downloads_total}</strong></p>
{stats_acessos}
<p style="margin-top:18px"><a class="btn small ghost" href="/admin/sair">Sair</a></p>
<h2 style="margin-top:36px">Livros ({len(books)})</h2>
<table class="admin-table"><tr><th>Título</th><th>Autor</th><th>Downloads</th><th>Leituras</th><th>Ações</th></tr>
{''.join(f'''<tr><td><a href="/livros/{b['slug']}">{esc(b['title'])}</a></td>
<td>{esc(b['author_name'])}</td><td>{b['downloads']}</td><td>{b['reads']}</td>
<td><a class="btn small ghost" href="/admin/livro/{b['id']}">Editar</a> {del_form(f"/admin/livro/{b['id']}/excluir")}</td></tr>''' for b in books)}
</table>
<h2 style="margin-top:36px">Podcasts ({len(pods)})</h2>
<table class="admin-table"><tr><th>Título</th><th>Criador</th><th>Episódios</th><th>Ações</th></tr>
{''.join(f'''<tr><td><a href="/podcasts/{p['slug']}">{esc(p['title'])}</a></td>
<td>{esc(p['creator'])}</td><td>{p['episodes']}</td>
<td>{del_form(f"/admin/podcast/{p['id']}/excluir")}</td></tr>''' for p in pods)}
</table>
<h2 style="margin-top:36px">Denúncias ({len(reports)})</h2>
<table class="admin-table"><tr><th>Alvo</th><th>Motivo</th><th>Contato</th><th>Data</th><th>Status</th></tr>
{''.join(f'''<tr><td>{esc(r['target_type'])} #{r['target_id']}</td><td>{esc(r['reason'])}</td>
<td>{esc(r['contact'])}</td><td>{fmt_date(r['created_at'])}</td><td>{esc(r['status'])}</td></tr>''' for r in reports)
 or '<tr><td colspan="5">Nenhuma denúncia.</td></tr>'}
</table></section>"""
    return layout("Painel administrativo", body)

def page_admin_edit_book(conn, book_id, csrf):
    b = conn.execute(BOOK_SELECT + " WHERE b.id=?", (book_id,)).fetchone()
    if not b: return None
    cats = [r["name"] for r in conn.execute("SELECT name FROM categories ORDER BY name")]
    body = f"""<section><h2>Editar livro</h2>
<form class="form" method="post" action="/admin/livro/{b['id']}" enctype="multipart/form-data">
<input type="hidden" name="csrf" value="{csrf}">
<label>Título</label><input name="title" value="{esc(b['title'])}" required>
<label>Autor (corrigir aqui move a obra para o registro certo)</label>
<input name="author" value="{esc(b['author_name'])}" required>
<label>Gênero</label><select name="category">
{''.join(f'<option {"selected" if c in (b["categories"] or "") else ""}>{esc(c)}</option>' for c in cats)}</select>
<label>Sinopse</label><textarea name="synopsis" rows="5">{esc(b['synopsis'])}</textarea>
<div class="row"><div><label>Idioma</label><input name="language" value="{esc(b['language'])}"></div>
<div><label>Ano</label><input name="year" type="number" value="{b['year'] or ''}"></div></div>
<label>Série/coleção</label><input name="serie" value="{esc(b['serie'] or '')}">
<div class="row"><div><label>Editora</label><input name="publisher" value="{esc(b['publisher'])}"></div>
<div><label>ISBN</label><input name="isbn" value="{esc(b['isbn'])}"></div></div>
<label>Substituir capa (opcional)</label><input name="cover" type="file" accept=".jpg,.jpeg,.png,.webp">
<label>Adicionar/substituir arquivo do livro (opcional)</label>
<input name="bookfile" type="file" accept=".pdf,.epub,.txt,.mobi,.zip">
<button class="btn" type="submit" style="margin-top:18px">Salvar</button>
<a class="btn ghost" href="/admin">Voltar</a></form></section>"""
    return layout("Editar livro", body)

# ---------------------------------------------------------------- uploads
MAGIC = {".pdf": [b"%PDF"], ".epub": [b"PK\x03\x04"], ".zip": [b"PK\x03\x04", b"PK\x05\x06"], ".mobi": [b"BOOKMOBI"],
         ".jpg": [b"\xff\xd8\xff"], ".jpeg": [b"\xff\xd8\xff"],
         ".png": [b"\x89PNG"], ".gif": [b"GIF8"],
         ".mp3": [b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"],
         ".ogg": [b"OggS"], ".wav": [b"RIFF"], ".m4a": [b"ftyp"]}
def validate_upload(filename, data, allowed, max_size):
    ext = Path(filename or "").suffix.lower()
    if ext not in allowed:
        return f"Formato não permitido: {ext or 'sem extensão'}. Aceitos: {', '.join(sorted(allowed))}."
    if not data: return "Arquivo vazio."
    if len(data) > max_size: return f"Arquivo maior que {human_size(max_size)}."
    magics = MAGIC.get(ext)
    if magics and not any(m in data[:64] for m in magics):
        return "O conteúdo do arquivo não corresponde à extensão declarada."
    if ext == ".txt":
        try: data[:8192].decode("utf-8")
        except UnicodeDecodeError:
            try: data[:8192].decode("latin-1")
            except Exception: return "TXT inválido."
    if ext == ".webp" and data[:4] != b"RIFF":
        return "O conteúdo do arquivo não corresponde à extensão declarada."
    return ""

def parse_multipart(body, content_type):
    m = re.search(r"boundary=(.+)$", content_type or "")
    if not m: return {}, {}
    boundary = m.group(1).strip().strip('"').encode()
    fields, files = {}, {}
    for part in body.split(b"--" + boundary):
        if part in (b"", b"--", b"--\r\n", b"\r\n"): continue
        if part.startswith(b"\r\n"): part = part[2:]
        if part.endswith(b"\r\n"): part = part[:-2]
        if part.endswith(b"--"): part = part[:-2].rstrip(b"\r\n")
        head, _, data = part.partition(b"\r\n\r\n")
        head = head.decode("utf-8", "ignore")
        name_m = re.search(r'name="([^"]+)"', head)
        if not name_m: continue
        name = name_m.group(1)
        file_m = re.search(r'filename="([^"]*)"', head)
        if file_m is not None:
            if file_m.group(1):
                if name in files:
                    files.setdefault('_multi_' + name, [files[name]]).append((file_m.group(1), data))
                else:
                    files[name] = (file_m.group(1), data)
        else:
            fields[name] = data.decode("utf-8", "ignore").strip()
    return fields, files

RATE = defaultdict(deque)
RATE_LOCK = threading.Lock()
def rate_limited(ip, bucket, limit, window=3600):
    now = time.time()
    with RATE_LOCK:
        if len(RATE) > 20000: RATE.clear()
        q = RATE[(ip, bucket)]
        while q and q[0] < now - window: q.popleft()
        if len(q) >= limit: return True
        q.append(now); return False
def hits(ip, bucket, window):
    now = time.time()
    with RATE_LOCK:
        q = RATE[(ip, bucket)]
        while q and q[0] < now - window: q.popleft()
        return len(q)
def captcha_ok(value):
    try:
        exp, sig = value.rsplit(".", 1)
        good = hmac.new(SECRET.encode(), ("humano:" + exp).encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except Exception:
        return False
def captcha_cookie():
    exp = str(int(time.time()) + 2 * 3600)
    sig = hmac.new(SECRET.encode(), ("humano:" + exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"

# ---------------------------------------------------------------- servidor
class Handler(BaseHTTPRequestHandler):
    server_version = "Partedemin"
    sys_version = ""
    timeout = 60
    def client_ip(self):
        xff = self.headers.get("X-Forwarded-For") or ""
        if xff: return xff.split(",")[0].strip()[:45]
        return self.client_address[0]
    def humano_ok(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            if part.strip().startswith("pa_humano="):
                return captcha_ok(part.strip()[len("pa_humano="):])
        return False
    def suspeito(self):
        ip = self.client_ip()
        ua = (self.headers.get("User-Agent") or "").lower()
        if any(b in ua for b in ("googlebot", "bingbot", "duckduckbot")):
            return False
        rapido = hits(ip, "geral", 60)
        if rapido > 150: return True
        if rapido > 40 and any(b in ua for b in
                ("bot", "crawl", "spider", "scrapy", "curl", "wget", "python-requests", "headless")):
            return True
        if rapido > 60 and not ua: return True
        return False
    def pagina_captcha(self):
        a, b = secrets.randbelow(8) + 2, secrets.randbelow(8) + 2
        token = hmac.new(SECRET.encode(), f"captcha:{a+b}".encode(), hashlib.sha256).hexdigest()[:24]
        body = f"""<section class="wrap" style="max-width:520px;margin:60px auto;text-align:center">
<h1>Calma aí 🌻</h1><p>Notamos muita movimentação vinda da sua conexão. Pra confirmar que você é uma pessoa de verdade, responda:</p>
<form method="post" action="/verificar-humano">
<p style="font-size:28px"><strong>{a} + {b} = ?</strong></p>
<input name="resposta" inputmode="numeric" required style="font-size:20px;padding:10px;width:120px;text-align:center">
<input type="hidden" name="token" value="{token}">
<p><button class="btn" type="submit">Confirmar e continuar</button></p></form></section>"""
        self.send_html(layout("Verificação", body), 429)
    def log_message(self, *args): pass
    def send_html(self, body, status=200, headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: https:; media-src 'self' https:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'self'; base-uri 'self'; form-action 'self'")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Strict-Transport-Security", "max-age=31536000")
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(data)
    def send_bytes(self, data, content_type="application/octet-stream", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers(); self.wfile.write(data)
    def redirect(self, to, headers=None):
        self.send_response(303); self.send_header("Location", to)
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers()
    def not_found(self):
        self.send_html(layout("Não encontrado",
            '<p class="empty">Página não encontrada. <a href="/" style="color:var(--accent)">Voltar ao início</a></p>'), 404)
    def session(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            if part.strip().startswith("pa_session="):
                v = part.strip()[len("pa_session="):]
                if valid_session(v): return v
        return ""
    def read_body(self, max_len=max(MAX_BOOK, MAX_AUDIO) + 10 * 1024 * 1024):
        length = int(self.headers.get("Content-Length") or 0)
        if length > max_len: raise ValueError("Requisição grande demais.")
        return self.rfile.read(length)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        _p = parsed.path.rstrip("/") or "/"
        if not _p.startswith(("/static", "/arquivo", "/capa", "/ler-arquivo", "/robots", "/sitemap")):
            rate_limited(self.client_ip(), "geral", 100000, 60)
            if self.suspeito() and not self.humano_ok() and not self.session():
                return self.pagina_captcha()
        path, q = parsed.path.rstrip("/") or "/", urllib.parse.parse_qs(parsed.query)
        conn = db()
        try:
            if not path.startswith(("/static", "/arquivo", "/api", "/admin",
                                    "/download", "/capa", "/ler-arquivo", "/converter/baixar",
                                    "/converter/ler", "/sitemap", "/robots")):
                dia = time.strftime("%Y-%m-%d")
                conn.execute("INSERT INTO visitas(dia,total) VALUES(?,1) "
                             "ON CONFLICT(dia) DO UPDATE SET total=total+1", (dia,))
                ref = self.headers.get("Referer") or ""
                origem = urllib.parse.urlparse(ref).netloc.lower() if ref else "direto"
                if "partedemin" in origem or "railway.app" in origem:
                    origem = "dentro do site"
                pais = (self.headers.get("CF-IPCountry") or
                        self.headers.get("X-Vercel-IP-Country") or
                        self.headers.get("X-Country") or "??")[:2].upper()
                ua = (self.headers.get("User-Agent") or "").lower()
                aparelho = "celular" if any(x in ua for x in
                    ("android", "iphone", "mobile")) else "computador"
                conn.execute("INSERT INTO acessos VALUES(?,?,?,?,1) ON CONFLICT"
                             "(dia,origem,pais,aparelho) DO UPDATE SET total=total+1",
                             (dia, origem[:80], pais, aparelho))
                conn.commit()
            if path == "/static/style.css":
                return self.send_html(CSS, headers={"Content-Type": "text/css; charset=utf-8"})
            if path == "/static/pix-qr.jpg":
                qr = BASE / "assets" / "pix-qr.jpg"
                if qr.exists():
                    return self.send_html(qr.read_bytes(), headers={"Content-Type": "image/jpeg"})
                return self.not_found()
            if path in ("/static/pdf.min.js", "/static/pdf.worker.min.js"):
                fp = BASE / "assets" / path.rsplit("/", 1)[1]
                if fp.exists():
                    return self.send_html(fp.read_bytes(), headers={
                        "Content-Type": "application/javascript",
                        "Cache-Control": "public, max-age=604800"})
                return self.not_found()
            if path == "/sw.js":
                fp = BASE / "assets" / "sw.js"
                if fp.exists():
                    return self.send_html(fp.read_bytes(), headers={
                        "Content-Type": "application/javascript",
                        "Service-Worker-Allowed": "/"})
                return self.not_found()
            if path == "/static/app.js":
                return self.send_html(JS, headers={"Content-Type": "application/javascript; charset=utf-8"})
            if path == "/": return self.send_html(page_home(conn))
            if path == "/explorar": return self.redirect("/livros")
            if path == "/livros": return self.send_html(page_books(conn, q))
            if path == "/autores": return self.send_html(page_authors(conn))
            if path == "/podcasts": return self.send_html(page_podcasts(conn))
            if path == "/busca": return self.send_html(page_search(conn, q))
            if path == "/404ee7fc8aac4b4eec19dede2bdaf499.txt":
                return self.send_bytes(b"404ee7fc8aac4b4eec19dede2bdaf499", "text/plain")
            if path == "/apoiar": return self.send_html(page_support())
            if path == "/converter": return self.send_html(page_converter())
            m = re.match(r"^/converter/(baixar|ler)/([a-f0-9]{32})$", path)
            if m:
                _limpar_conversoes()
                fp = CONV_DIR / (m.group(2) + ".pdf")
                meta = CONV_DIR / (m.group(2) + ".json")
                if not fp.exists(): return self.not_found()
                nome = "convertido.pdf"
                try: nome = json.loads(meta.read_text()).get("nome", nome)
                except Exception: pass
                headers = {"Content-Type": "application/pdf",
                           "X-Content-Type-Options": "nosniff"}
                if m.group(1) == "baixar":
                    headers["Content-Disposition"] = \
                        f"attachment; filename*=UTF-8''{urllib.parse.quote(nome)}"
                return self.send_html(fp.read_bytes(), headers=headers)
            if path == "/contribuir":
                token = urllib.parse.parse_qs(parsed.query).get("convertido", [""])[0]
                titulo = ""
                if re.fullmatch(r"[a-f0-9]{32}", token or ""):
                    meta = CONV_DIR / (token + ".json")
                    if meta.exists() and (CONV_DIR / (token + ".pdf")).exists():
                        try: titulo = json.loads(meta.read_text()).get("titulo", "")
                        except Exception: pass
                    else:
                        token = ""
                else:
                    token = ""
                return self.send_html(page_contribute(conn, convertido=token, titulo=titulo))
            if path == "/contribuir/podcast": return self.send_html(page_contribute_podcast())
            if path in ("/.well-known/security.txt", "/security.txt"):
                return self.send_html("Contact: mailto:kelviskaleb2@gmail.com\nPreferred-Languages: pt, en\n",
                                      headers={"Content-Type": "text/plain"})
            if path == "/robots.txt":
                return self.send_html("User-agent: *\nAllow: /\nDisallow: /admin\nSitemap: /sitemap.xml\n",
                                      headers={"Content-Type": "text/plain"})
            if path == "/sitemap.xml":
                urls = ["/", "/livros", "/podcasts", "/autores", "/contribuir"]
                urls += [f"/livros/{r['slug']}" for r in conn.execute("SELECT slug FROM books")]
                urls += [f"/autores/{r['slug']}" for r in conn.execute("SELECT slug FROM authors")]
                urls += [f"/podcasts/{r['slug']}" for r in conn.execute("SELECT slug FROM podcasts")]
                host = self.headers.get("Host", "localhost")
                xml = '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + \
                    "".join(f"<url><loc>http://{host}{u}</loc></url>" for u in urls) + "</urlset>"
                return self.send_html(xml, headers={"Content-Type": "application/xml"})
            if path == "/api/buscar-livro":
                q = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
                if rate_limited(self.client_ip(), "metadados", 60):
                    return self.send_html("[]", headers={"Content-Type":"application/json"}, status=429)
                return self.send_html(json.dumps(buscar_metadados(q), ensure_ascii=False),
                    headers={"Content-Type":"application/json; charset=utf-8"})
            if path == "/api/sugestoes":
                term = q.get("q", [""])[0].strip()
                books, authors, pods = search_all(conn, term) if term else ([], [], [])
                out = [{"label": f"📚 {b['title']} — {b['author_name']}", "url": f"/livros/{b['slug']}"} for b in books[:5]]
                out += [{"label": f"✍️ {a['name']}", "url": f"/autores/{a['slug']}"} for a in authors[:3]]
                out += [{"label": f"🎧 {p['title']}", "url": f"/podcasts/{p['slug']}"} for p in pods[:3]]
                return self.send_html(json.dumps(out, ensure_ascii=False),
                                      headers={"Content-Type": "application/json; charset=utf-8"})
            m = re.match(r"^/livros/([\w-]+)$", path)
            if m:
                page = page_book(conn, m.group(1))
                return self.send_html(page) if page else self.not_found()
            m = re.match(r"^/autores/([\w-]+)$", path)
            if m:
                page = page_author(conn, m.group(1))
                return self.send_html(page) if page else self.not_found()
            m = re.match(r"^/podcasts/([\w-]+)$", path)
            if m:
                page = page_podcast(conn, m.group(1))
                return self.send_html(page) if page else self.not_found()
            m = re.match(r"^/capa/([\w-]+)\.svg$", path)
            if m:
                b = conn.execute("SELECT b.title, a.name FROM books b JOIN authors a ON a.id=b.author_id WHERE b.slug=?",
                                 (m.group(1),)).fetchone()
                title, author = (b["title"], b["name"]) if b else (m.group(1).replace("-", " ").title(), "Partedemin")
                return self.send_html(cover_svg(title, author),
                                      headers={"Content-Type": "image/svg+xml"})
            m = re.match(r"^/kindle/([\w-]+)$", path)
            if m: return self.serve_kindle(conn, m.group(1))
            m = re.match(r"^/ler/([\w-]+)$", path)
            if m:
                page = page_reader(conn, m.group(1))
                return self.send_html(page) if page else self.not_found()
            m = re.match(r"^/ler-epub/([\w-]+)$", path)
            if m: return self.serve_epub_pdf(conn, m.group(1))
            m = re.match(r"^/ler-arquivo/(\d+)$", path)
            if m: return self.serve_reader_file(conn, int(m.group(1)))
            m = re.match(r"^/arquivo/(\d+)$", path)
            if m: return self.serve_file(conn, int(m.group(1)), download=False)
            m = re.match(r"^/download/(livro|episodio)/(\d+)$", path)
            if m: return self.serve_file(conn, int(m.group(2)), download=True, kind=m.group(1))
            m = re.match(r"^/denunciar/(livro|podcast)/(\d+)$", path)
            if m: return self.send_html(page_report(m.group(1), int(m.group(2))))
            if path == "/verificar-humano":
                resp = fields.get("resposta", "").strip()
                good = hmac.new(SECRET.encode(), f"captcha:{resp}".encode(), hashlib.sha256).hexdigest()[:24]
                if resp.isdigit() and hmac.compare_digest(fields.get("token", ""), good):
                    return self.redirect("/", {"Set-Cookie":
                        f"pa_humano={captcha_cookie()}; Path=/; HttpOnly; SameSite=Lax; Max-Age=7200"})
                return self.pagina_captcha()
            if path == "/admin/login": return self.send_html(page_admin_login())
            if path == "/admin/sair":
                return self.redirect("/", {"Set-Cookie": "pa_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"})
            if path == "/admin":
                sess = self.session()
                if not sess: return self.redirect("/admin/login")
                return self.send_html(page_admin(conn, csrf_token(sess),
                                                 q.get("msg", [""])[0]))
            m = re.match(r"^/admin/livro/(\d+)$", path)
            if m:
                sess = self.session()
                if not sess: return self.redirect("/admin/login")
                page = page_admin_edit_book(conn, int(m.group(1)), csrf_token(sess))
                return self.send_html(page) if page else self.not_found()
            return self.not_found()
        finally:
            conn.close()

    def _count_download(self, conn, file_id, kind):
        ip_hash = hashlib.sha256((self.client_ip() + SECRET).encode()).hexdigest()
        if kind == "livro":
            bf = conn.execute("SELECT book_id FROM book_files WHERE file_id=?", (file_id,)).fetchone()
            if bf:
                conn.execute("UPDATE books SET downloads=downloads+1 WHERE id=?", (bf["book_id"],))
                conn.execute("INSERT INTO downloads(file_id,book_id,ip_hash,created_at) VALUES(?,?,?,?)",
                             (file_id, bf["book_id"], ip_hash, int(time.time())))
        else:
            ep = conn.execute("SELECT id FROM podcast_episodes WHERE audio_file_id=?", (file_id,)).fetchone()
            if ep:
                conn.execute("UPDATE podcast_episodes SET downloads=downloads+1 WHERE id=?", (ep["id"],))
                conn.execute("INSERT INTO downloads(file_id,episode_id,ip_hash,created_at) VALUES(?,?,?,?)",
                             (file_id, ep["id"], ip_hash, int(time.time())))
        conn.commit()

    def serve_kindle(self, conn, slug):
        b = conn.execute('SELECT * FROM books WHERE slug=?', (slug,)).fetchone()
        if not b: return self.not_found()
        f = conn.execute("SELECT f.* FROM book_files bf JOIN files f ON f.id=bf.file_id "
                         "WHERE bf.book_id=? AND bf.format='PDF' LIMIT 1", (b['id'],)).fetchone()
        if not f: return self.not_found()
        cache = DATA / 'kindle'; cache.mkdir(parents=True, exist_ok=True)
        destino = cache / (slug + '.pdf')
        if not destino.exists():
            if f['stored_name'].startswith('s3/') and S3_ON:
                url = s3_presigned(f['stored_name'][3:], 3600, None, 'application/pdf')
                with urllib.request.urlopen(url, timeout=300) as r:
                    original = r.read()
            else:
                original = (UPLOADS / 'livros' / f['stored_name']).read_bytes()
            try:
                gerar_pdf_leve(original, destino)
            except Exception:
                destino.unlink(missing_ok=True)
                return self.send_html(layout('Versão leve', '<p class="empty">Não consegui gerar a versão leve desta obra.</p>'), 500)
        conn.execute('UPDATE books SET downloads=downloads+1 WHERE id=?', (b['id'],))
        conn.commit()
        nome = urllib.parse.quote(b['title'] + ' (Kindle).pdf')
        return self.send_html(destino.read_bytes(), headers={
            'Content-Type': 'application/pdf',
            'Content-Disposition': "attachment; filename*=UTF-8''" + nome})

    def serve_epub_pdf(self, conn, slug):
        b = conn.execute("SELECT id FROM books WHERE slug=?", (slug,)).fetchone()
        if not b: return self.not_found()
        f = conn.execute("""SELECT f.* FROM book_files bf JOIN files f ON f.id=bf.file_id
            WHERE bf.book_id=? AND bf.format='EPUB' LIMIT 1""", (b["id"],)).fetchone()
        if not f: return self.not_found()
        cache = DATA / "epub-cache"; cache.mkdir(parents=True, exist_ok=True)
        destino = cache / f"{f['id']}.pdf"
        if not destino.exists():
            bruto = (urllib.request.urlopen(s3_presigned(f["stored_name"][3:], 600), timeout=120).read() if f["stored_name"].startswith("s3/") and S3_ON else (UPLOADS / "livros" / f["stored_name"]).read_bytes())
            if not bruto: return self.not_found()
            try: destino.write_bytes(epub_para_pdf(bruto))
            except Exception: return self.not_found()
        data = destino.read_bytes()
        return self.send_html(data, headers={"Content-Type": "application/pdf",
            "Accept-Ranges": "bytes"})
    def serve_reader_file(self, conn, file_id):
        """Entrega o PDF em pedaços (Range) pro leitor abrir sem baixar tudo."""
        row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        if not row or row["kind"] != "livro": return self.not_found()
        rng = self.headers.get("Range", "")
        if row["stored_name"].startswith("s3/") and S3_ON:
            url = s3_presigned(row["stored_name"][3:], 3600, None, "application/pdf")
            req = urllib.request.Request(url, headers={"Range": rng} if rng else {})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = r.read()
                    self.send_response(r.status)
                    self.send_header("Content-Type", "application/pdf")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(len(data)))
                    cr = r.headers.get("Content-Range")
                    if cr: self.send_header("Content-Range", cr)
                    self.end_headers(); self.wfile.write(data); return
            except Exception:
                return self.not_found()
        fp = UPLOADS / "livros" / row["stored_name"]
        if not fp.exists(): return self.not_found()
        data = fp.read_bytes()
        m = re.match(r"bytes=(\d+)-(\d*)", rng or "")
        if m:
            start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else len(data) - 1
            end = min(end, len(data) - 1); chunk = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers(); self.wfile.write(chunk); return
        return self.send_html(data, headers={"Content-Type": "application/pdf",
                                             "Accept-Ranges": "bytes"})

    def serve_file(self, conn, file_id, download, kind=None):
        row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        if not row: return self.not_found()
        folder = {"capa": "capas", "livro": "livros", "audio": "audios", "autor": "autores"}[row["kind"]]
        fp = UPLOADS / folder / row["stored_name"]
        if not download and row["kind"] == "livro" and not self.headers.get("Range"):
            bf = conn.execute("SELECT book_id FROM book_files WHERE file_id=?", (file_id,)).fetchone()
            if bf:
                conn.execute("UPDATE books SET reads=reads+1 WHERE id=?", (bf["book_id"],))
                conn.commit()
        if row["stored_name"].startswith("s3/"):
            if not S3_ON:
                return self.send_html(layout("Arquivo indisponível",
                    '<p class="empty">Este arquivo está indisponível no momento.</p>'), 404)
            if download:
                self._count_download(conn, file_id, kind)
            mime = row["mime"]
            disp = None
            if download:
                safe = urllib.parse.quote(row["original_name"])
                disp = f"attachment; filename*=UTF-8''{safe}"
            url = s3_presigned(row["stored_name"][3:], 3600, disp, mime)
            self.send_response(302); self.send_header("Location", url)
            self.send_header("Cache-Control", "no-store"); self.end_headers(); return
        if not fp.exists():
            return self.send_html(layout("Arquivo indisponível",
                '<p class="empty">Este arquivo está indisponível no momento.</p>'), 404)
        if download:
            ip_hash = hashlib.sha256((self.client_ip() + SECRET).encode()).hexdigest()
            if kind == "livro":
                bf = conn.execute("SELECT book_id FROM book_files WHERE file_id=?", (file_id,)).fetchone()
                if bf:
                    conn.execute("UPDATE books SET downloads=downloads+1 WHERE id=?", (bf["book_id"],))
                    conn.execute("INSERT INTO downloads(file_id,book_id,ip_hash,created_at) VALUES(?,?,?,?)",
                                 (file_id, bf["book_id"], ip_hash, int(time.time())))
            else:
                ep = conn.execute("SELECT id FROM podcast_episodes WHERE audio_file_id=?", (file_id,)).fetchone()
                if ep:
                    conn.execute("UPDATE podcast_episodes SET downloads=downloads+1 WHERE id=?", (ep["id"],))
                    conn.execute("INSERT INTO downloads(file_id,episode_id,ip_hash,created_at) VALUES(?,?,?,?)",
                                 (file_id, ep["id"], ip_hash, int(time.time())))
            conn.commit()
        data = fp.read_bytes()
        mime = row["mime"]
        if row["original_name"].endswith(".svg"): mime = "image/svg+xml"
        headers = {"Content-Type": mime, "X-Content-Type-Options": "nosniff"}
        if download:
            safe = urllib.parse.quote(row["original_name"])
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{safe}"
        # suporte a range p/ o player de áudio poder avançar/retroceder
        rng = self.headers.get("Range", "")
        m = re.match(r"bytes=(\d+)-(\d*)", rng or "")
        if m and not download:
            start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else len(data) - 1
            end = min(end, len(data) - 1)
            chunk = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers(); self.wfile.write(chunk); return
        headers["Accept-Ranges"] = "bytes"
        return self.send_html(data, headers=headers)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        ip = self.client_ip()
        conn = db()
        try:
            ctype = self.headers.get("Content-Type", "")
            if "multipart/form-data" in ctype:
                fields, files = parse_multipart(self.read_body(), ctype)
            else:
                raw = self.read_body(1024 * 1024).decode("utf-8", "ignore")
                fields = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
                files = {}

            m = re.match(r"^/avaliar/(\d+)$", path)
            if m:
                nota = int(fields.get("nota", "0") or 0)
                if not 1 <= nota <= 5:
                    return self.send_html("{}", headers={"Content-Type": "application/json"}, status=400)
                ip_hash = hashlib.sha256((ip + SECRET).encode()).hexdigest()
                conn.execute("INSERT INTO avaliacoes(book_id,ip_hash,nota) VALUES(?,?,?) ON CONFLICT(book_id,ip_hash) DO UPDATE SET nota=excluded.nota", (int(m.group(1)), ip_hash, nota))
                conn.commit()
                av = conn.execute("SELECT COALESCE(AVG(nota),0) media, COUNT(*) votos FROM avaliacoes WHERE book_id=?", (int(m.group(1)),)).fetchone()
                return self.send_html(json.dumps({"media": av["media"], "votos": av["votos"]}), headers={"Content-Type": "application/json"})
            if path == "/converter":
                if rate_limited(ip, "converter", 10):
                    return self.send_html(page_converter(
                        "Muitas conversões seguidas. Tente de novo em uma hora.", True), 429)
                return self.handle_convert(conn, fields, files)
            if path == "/converter/publicar-separados":
                publicados = []
                for tk in fields.get("tokens", "").split(",")[:20]:
                    tk = tk.strip()
                    if not re.fullmatch(r"[\w-]{6,40}", tk): continue
                    fp = CONV_DIR / (tk + ".pdf"); jp = CONV_DIR / (tk + ".json")
                    if not fp.exists() or not jp.exists(): continue
                    meta = json.loads(jp.read_text())
                    titulo_i = meta.get("titulo", "Livro")[:200]
                    autor_i = meta.get("autor") or "Autor desconhecido"
                    dados = fp.read_bytes()
                    capa_id = None; sinopse_i = ""; ano_i = None
                    try:
                        cands = buscar_metadados(titulo_i + " " + autor_i)
                        if cands:
                            c0 = next((c for c in cands if c.get("cover")), cands[0])
                            sinopse_i = (c0.get("synopsis") or "")[:2000]
                            ano_i = c0.get("year") if isinstance(c0.get("year"), int) else None
                            if c0.get("cover"):
                                baixada = baixar_capa_url(c0["cover"][:500])
                                if baixada: capa_id = store_file(conn, "capa", baixada[0], baixada[1])
                    except Exception:
                        pass
                    if not capa_id:
                        capa_id = store_file(conn, "capa", slugify(titulo_i) + ".svg",
                                             cover_svg(titulo_i, autor_i))
                    a = get_or_create_author(conn, autor_i[:120])
                    if conn.execute("SELECT 1 FROM books WHERE author_id=? AND lower(title)=lower(?)",
                                    (a["id"], titulo_i)).fetchone():
                        continue
                    slug_i = unique_slug(conn, "books", slugify(titulo_i))
                    cur = conn.execute(
                        "INSERT INTO books(title,slug,author_id,synopsis,language,year,publisher,edition,isbn,cover_file_id,created_at,serie)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (titulo_i, slug_i, a["id"], sinopse_i, "Português", ano_i, "", "", "",
                         capa_id, int(time.time()), meta.get("serie", "")[:120]))
                    fid = store_file(conn, "livro", titulo_i + ".pdf", dados)
                    conn.execute("INSERT INTO book_files(book_id,file_id,format,edition) VALUES(?,?,?,?)",
                                 (cur.lastrowid, fid, "PDF", "Edição principal"))
                    publicados.append(slug_i)
                conn.commit()
                if publicados:
                    return self.redirect(f"/livros/{publicados[0]}")
                return self.send_html(page_converter("Nada para publicar (talvez já estejam no acervo).", True), 400)
            if path == "/contribuir":
                if rate_limited(ip, "upload", 10):
                    return self.send_html(page_contribute(conn, "Muitos envios seguidos. Tente de novo em uma hora.", True), 429)
                return self.handle_book_upload(conn, fields, files)
            if path == "/contribuir/podcast":
                if rate_limited(ip, "upload", 10):
                    return self.send_html(page_contribute_podcast("Muitos envios seguidos. Tente de novo em uma hora.", True), 429)
                return self.handle_podcast_upload(conn, fields, files)
            m = re.match(r"^/denunciar/(livro|podcast)/(\d+)$", path)
            if m:
                if rate_limited(ip, "report", 20):
                    return self.send_html(page_report(m.group(1), int(m.group(2)), "Muitas denúncias seguidas."), 429)
                reason = fields.get("reason", "")[:2000]
                if not reason:
                    return self.send_html(page_report(m.group(1), int(m.group(2))), 400)
                conn.execute("INSERT INTO reports(target_type,target_id,reason,contact,created_at) VALUES(?,?,?,?,?)",
                             (m.group(1), int(m.group(2)), reason, fields.get("contact", "")[:200], int(time.time())))
                conn.commit()
                return self.send_html(page_report(m.group(1), int(m.group(2)),
                    "Denúncia registrada. Obrigado por ajudar a manter o arquivo livre e legal."))
            if path == "/admin/login":
                if rate_limited(ip, "login", 5, 900):
                    return self.send_html(page_admin_login("Muitas tentativas. Aguarde 15 minutos."), 429)
                admin = conn.execute("SELECT * FROM administrators WHERE username=?",
                                     (fields.get("username", ""),)).fetchone()
                if admin and check_password(fields.get("password", ""), admin["password_hash"]):
                    cookie = session_cookie(admin["username"])
                    return self.redirect("/admin", {"Set-Cookie":
                        f"pa_session={cookie}; Path=/; HttpOnly; SameSite=Lax; Max-Age=28800"})
                time.sleep(1.5)
                return self.send_html(page_admin_login("Usuário ou senha incorretos."), 401)
            # rotas administrativas (exigem sessão + CSRF)
            if path.startswith("/admin/"):
                sess = self.session()
                if not sess: return self.redirect("/admin/login")
                if fields.get("csrf") != csrf_token(sess):
                    return self.send_html(layout("Erro", '<p class="empty">Token de segurança inválido.</p>'), 403)
                if path == "/admin/limpar-disco":
                    import shutil as _sh
                    liberado = 0
                    for pasta in (CONV_DIR, DATA / "kindle"):
                        if pasta.exists():
                            for fp in pasta.iterdir():
                                try:
                                    liberado += fp.stat().st_size; fp.unlink()
                                except Exception:
                                    pass
                    uso = _sh.disk_usage(str(DATA))
                    return self.send_bytes(json.dumps(
                        {"liberado_mb": round(liberado/1048576,1),
                         "livre_mb": round(uso.free/1048576,1),
                         "total_mb": round(uso.total/1048576,1)}).encode(),
                        "application/json")
                if path == "/admin/migrar-bucket":
                    return self.admin_migrate_bucket(conn)
                m = re.match(r"^/admin/livro/(\d+)/excluir$", path)
                if m: return self.admin_delete_book(conn, int(m.group(1)))
                m = re.match(r"^/admin/podcast/(\d+)/excluir$", path)
                if m: return self.admin_delete_podcast(conn, int(m.group(1)))
                m = re.match(r"^/admin/livro/(\d+)$", path)
                if m: return self.admin_edit_book(conn, int(m.group(1)), fields, files)
            return self.not_found()
        except ValueError as e:
            return self.send_html(layout("Erro", f'<p class="empty">{esc(e)}</p>'), 413)
        finally:
            conn.close()

    def handle_convert(self, conn, f, files):
        if "hqfile" not in files:
            return self.send_html(page_converter("Escolha um arquivo .cbr ou .cbz.", True), 400)
        fname, data = files["hqfile"]
        if Path(fname).suffix.lower() not in (".cbr", ".cbz") and data[:4] != b"Rar!" and data[:2] != b"PK":
            return self.send_html(page_converter(
                "Esse arquivo não parece um CBR/CBZ. Confira se é a HQ mesmo.", True), 400)
        if len(data) > 500 * 1024 * 1024:
            return self.send_html(page_converter("Arquivo maior que 500 MB.", True), 400)
        _limpar_conversoes()
        token = secrets.token_hex(16)
        titulo = Path(fname).stem.replace("_", " ").replace("-", " ").strip()[:160] or "HQ convertida"
        destino = CONV_DIR / (token + ".pdf")
        try:
            if Path(fname).suffix.lower() == ".epub":
                _mt, _ma, _partes = _epub_partes(data)
                if len(_partes) > 1:
                    base = re.sub(r"(?i)\b(coleção|colecao|box|completo|todos os livros)\b", "", _mt or titulo).strip(" -–") or titulo
                    itens = []
                    for i, (_t, _ps) in enumerate(_partes, 1):
                        _nome_parte = re.sub(r"^\d+_", "", _t).replace("-", " ").strip()
                        titulo_i = _nome_parte.title() if "_" in _t else f"{base} {i}"
                        _pdf = _pdf_de_paragrafos(_ps)
                        _tk = secrets.token_urlsafe(10)
                        (CONV_DIR / (_tk + ".pdf")).write_bytes(_pdf)
                        (CONV_DIR / (_tk + ".json")).write_text(json.dumps(
                            {"nome": titulo_i + ".pdf", "titulo": titulo_i,
                             "paginas": 0, "autor": _ma, "serie": base, "volume": i},
                            ensure_ascii=False))
                        itens.append((_tk, titulo_i, len(_pdf)))
                    return self.send_html(page_converter(separados=(base, _ma, itens)))
                pdf_bytes = epub_para_pdf(data)
                destino.write_bytes(pdf_bytes)
                import fitz as _fitz
                paginas = len(_fitz.open(stream=pdf_bytes, filetype="pdf"))
                capa = None
            else:
                _none, paginas, capa = converter_cbr_pdf(fname, data, out_path=destino)
        except ValueError as e:
            destino.unlink(missing_ok=True)
            return self.send_html(page_converter(str(e), True), 400)
        except Exception:
            destino.unlink(missing_ok=True)
            return self.send_html(page_converter(
                "Algo deu errado na conversão. Confira se o arquivo abre no seu leitor e tente de novo.", True), 400)
        pdf = destino
        if capa: (CONV_DIR / (token + ".jpg")).write_bytes(capa)
        (CONV_DIR / (token + ".json")).write_text(json.dumps(
            {"nome": titulo + ".pdf", "titulo": titulo, "paginas": paginas},
            ensure_ascii=False))
        return self.send_html(page_converter(
            resultado=(token, titulo + ".pdf", paginas, destino.stat().st_size)))

    def handle_book_upload(self, conn, f, files):
        _limpar_conversoes()
        title, author = f.get("title", "")[:200], f.get("author", "")[:120]
        token = f.get("convertido", "")
        capa_convertida = None
        if "bookfile" not in files and re.fullmatch(r"[a-f0-9]{32}", token or ""):
            fp = CONV_DIR / (token + ".pdf")
            if not fp.exists():
                return self.send_html(page_contribute(conn,
                    "O arquivo convertido expirou. Converta de novo na aba Converter CBR.", True), 400)
            fname, data = (title or "hq") + ".pdf", fp.read_bytes()
            capa_fp = CONV_DIR / (token + ".jpg")
            if capa_fp.exists(): capa_convertida = capa_fp.read_bytes()
        elif "bookfile" in files:
            fname, data = files["bookfile"]
        else:
            fname, data = "", b""
        if not title or not author or not data or not f.get("declaration"):
            return self.send_html(page_contribute(conn,
                "Preencha título, autor, arquivo e a declaração de autorização.", True), 400)
        if Path(fname).suffix.lower() == ".epub":
            try:
                data = epub_para_pdf(data)
            except Exception:
                return self.send_html(page_contribute(conn, "Não consegui converter este EPUB.", True), 400)
            fname = Path(fname).stem + ".pdf"
            convertido_agora = True
        elif Path(fname).suffix.lower() in (".cbr", ".cbz") or data[:4] == b"Rar!":
            try:
                data, _pag, capa_convertida = converter_cbr_pdf(fname, data)
            except ValueError as e:
                return self.send_html(page_contribute(conn, str(e), True), 400)
            fname = Path(fname).stem + ".pdf"
            convertido_agora = True
        if data[:4] == b"%PDF" and not locals().get("convertido_agora") and not capa_convertida:
            data = linearizar_pdf(data)
        err = validate_upload(fname, data, BOOK_EXTS, MAX_BOOK)
        if err: return self.send_html(page_contribute(conn, err, True), 400)
        cover_id = None
        if "cover" in files:
            cf, cdata = files["cover"]
            err = validate_upload(cf, cdata, IMAGE_EXTS, MAX_IMAGE)
            if err: return self.send_html(page_contribute(conn, "Capa: " + err, True), 400)
            cover_id = store_file(conn, "capa", cf, cdata)
        elif capa_convertida or data[:4] == b"%PDF":
            # a primeira página vira a capa (HQ e PDF)
            capa = capa_convertida or capa_primeira_pagina_pdf(data)
            if capa:
                cover_id = store_file(conn, "capa", "capa.jpg", capa)
        elif f.get("cover_url"):
            baixada = baixar_capa_url(f["cover_url"][:500])
            if baixada:
                cover_id = store_file(conn, "capa", baixada[0], baixada[1])
        if not cover_id and f.get("cover_url"):
            baixada = baixar_capa_url(f["cover_url"][:500])
            if baixada:
                cover_id = store_file(conn, "capa", baixada[0], baixada[1])
        if not cover_id:
            cover_id = store_file(conn, "capa", slugify(title) + ".svg", cover_svg(title, author))
        a = get_or_create_author(conn, author)
        existente = conn.execute(
            'SELECT * FROM books WHERE author_id=? AND lower(title)=lower(?)',
            (a['id'], title)).fetchone()
        if existente:
            todos = [(fname, data)] + files.get('_multi_bookfile', [])[1:]
            for extra_nome, extra_data in todos:
                if extra_data[:4] == b'%PDF':
                    extra_data = linearizar_pdf(extra_data)
                if validate_upload(extra_nome, extra_data, BOOK_EXTS, MAX_BOOK):
                    continue
                efid = store_file(conn, 'livro', extra_nome, extra_data)
                conn.execute("INSERT INTO book_files(book_id,file_id,format,edition) VALUES(?,?,?,?)",
                             (existente['id'], efid, Path(extra_nome).suffix[1:].upper(),
                              Path(extra_nome).stem.replace('_', ' ').replace('-', ' ')[:60]))
            conn.commit()
            return self.redirect(f"/livros/{existente['slug']}")
        slug = unique_slug(conn, "books", slugify(title))
        year = int(f["year"]) if f.get("year", "").isdigit() else None
        cur = conn.execute(
            "INSERT INTO books(title,slug,author_id,synopsis,language,year,publisher,edition,isbn,cover_file_id,created_at,serie)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (title, slug, a["id"], f.get("synopsis", "")[:4000], f.get("language", "Português")[:40],
             year, f.get("publisher", "")[:120], f.get("edition", "")[:40],
             f.get("isbn", "")[:30], cover_id, int(time.time()), (f.get("serie", "")[:120] or _serie_do_titulo(title))))
        book_id = cur.lastrowid
        cat = conn.execute("SELECT id FROM categories WHERE name=?", (f.get("category", ""),)).fetchone()
        if cat: conn.execute("INSERT OR IGNORE INTO book_categories VALUES(?,?)", (book_id, cat["id"]))
        fid = store_file(conn, "livro", fname, data)
        conn.execute("INSERT INTO book_files(book_id,file_id,format,edition) VALUES(?,?,?,?)",
                     (book_id, fid, Path(fname).suffix[1:].upper(),
                      f.get('edition', '')[:40] or 'Edição principal'))
        for extra_nome, extra_data in files.get('_multi_bookfile', [])[1:]:
            if extra_data[:4] == b'Rar!' or Path(extra_nome).suffix.lower() in ('.cbr', '.cbz'):
                try:
                    extra_data, _p, _c = converter_cbr_pdf(extra_nome, extra_data)
                    extra_nome = Path(extra_nome).stem + '.pdf'
                except ValueError:
                    continue
            if extra_data[:4] == b'%PDF':
                extra_data = linearizar_pdf(extra_data)
            if validate_upload(extra_nome, extra_data, BOOK_EXTS, MAX_BOOK):
                continue
            efid = store_file(conn, 'livro', extra_nome, extra_data)
            conn.execute("INSERT INTO book_files(book_id,file_id,format,edition) VALUES(?,?,?,?)",
                         (book_id, efid, Path(extra_nome).suffix[1:].upper(),
                          Path(extra_nome).stem.replace('_', ' ').replace('-', ' ')[:60]))
        conn.commit()
        organizar_livro(conn, book_id)
        if data[:4] == b"%PDF" and len(data) > 45 * 1024 * 1024:
            # versao Kindle gerada automaticamente em segundo plano
            def _gerar_kindle(dados=data, destino_slug=slug):
                try:
                    cache = DATA / "kindle"; cache.mkdir(parents=True, exist_ok=True)
                    destino = cache / (destino_slug + ".pdf")
                    if not destino.exists():
                        gerar_pdf_leve(dados, destino)
                except Exception:
                    pass
            threading.Thread(target=_gerar_kindle, daemon=True).start()
        return self.redirect(f"/livros/{slug}")

    def handle_podcast_upload(self, conn, f, files):
        title, program, creator = f.get("title", "")[:200], f.get("program", "")[:160], f.get("creator", "")[:120]
        external = f.get("external_url", "")[:500]
        if external and not external.startswith(("http://", "https://")):
            external = ""
        if not title or not program or not creator or not f.get("declaration"):
            return self.send_html(page_contribute_podcast(
                "Preencha título, programa, criador e a declaração.", True), 400)
        if "audiofile" not in files and not external:
            return self.send_html(page_contribute_podcast(
                "Envie o arquivo de áudio ou um link autorizado.", True), 400)
        cover_id = None
        if "cover" in files:
            cf, cdata = files["cover"]
            err = validate_upload(cf, cdata, IMAGE_EXTS, MAX_IMAGE)
            if err: return self.send_html(page_contribute_podcast("Capa: " + err, True), 400)
            cover_id = store_file(conn, "capa", cf, cdata)
        else:
            cover_id = store_file(conn, "capa", slugify(program) + ".svg", cover_svg(program, creator))
        pod = conn.execute("SELECT * FROM podcasts WHERE lower(program)=lower(?) AND lower(creator)=lower(?)",
                           (program, creator)).fetchone()
        if not pod:
            slug = unique_slug(conn, "podcasts", slugify(program))
            cur = conn.execute(
                "INSERT INTO podcasts(title,slug,program,creator,description,category,language,cover_file_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (program, slug, program, creator, f.get("description", "")[:3000],
                 f.get("category", "")[:80], f.get("language", "Português")[:40],
                 cover_id, int(time.time())))
            pod = conn.execute("SELECT * FROM podcasts WHERE id=?", (cur.lastrowid,)).fetchone()
        audio_id = None
        if "audiofile" in files:
            af, adata = files["audiofile"]
            err = validate_upload(af, adata, AUDIO_EXTS, MAX_AUDIO)
            if err: return self.send_html(page_contribute_podcast(err, True), 400)
            audio_id = store_file(conn, "audio", af, adata)
        conn.execute(
            "INSERT INTO podcast_episodes(podcast_id,title,description,duration,audio_file_id,external_url,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (pod["id"], title, f.get("description", "")[:3000], f.get("duration", "")[:30],
             audio_id, external, int(time.time())))
        conn.commit()
        return self.redirect(f"/podcasts/{pod['slug']}")

    def admin_migrate_bucket(self, conn):
        if not S3_ON:
            return self.send_html(json.dumps({"erro":"bucket nao configurado"}),
                headers={"Content-Type":"application/json"}, status=400)
        rows=conn.execute("SELECT * FROM files WHERE stored_name NOT LIKE 's3/%'").fetchall()
        ok=falhas=bytes_total=0; erros=[]
        for row in rows:
            folder={"capa":"capas","livro":"livros","audio":"audios","autor":"autores"}[row["kind"]]
            fp=UPLOADS/folder/row["stored_name"]
            if not fp.exists():
                falhas+=1; erros.append(f"{row['id']}: arquivo local ausente"); continue
            data=fp.read_bytes(); key=f"{folder}/{row['stored_name']}"
            try:
                if not s3_put(key,data,row["mime"]): raise RuntimeError("put recusado")
                # confere via URL assinada (HEAD nao; GET parcial com range nao suportado aqui: usa tamanho)
                conn.execute("UPDATE files SET stored_name=? WHERE id=?",("s3/"+key,row["id"]))
                conn.commit(); fp.unlink(missing_ok=True)
                ok+=1; bytes_total+=len(data)
            except Exception as e:
                falhas+=1; erros.append(f"{row['id']}: {e}")
        restantes=conn.execute("SELECT COUNT(*) c FROM files WHERE stored_name NOT LIKE 's3/%'").fetchone()["c"]
        return self.send_html(json.dumps({"migrados":ok,"falhas":falhas,
            "bytes":bytes_total,"restantes_locais":restantes,"erros":erros[:10]}),
            headers={"Content-Type":"application/json"})

    def admin_delete_book(self, conn, book_id):
        b = conn.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not b: return self.not_found()
        file_ids = [r["file_id"] for r in
                    conn.execute("SELECT file_id FROM book_files WHERE book_id=?", (book_id,))]
        conn.execute("DELETE FROM downloads WHERE book_id=?", (book_id,))
        conn.execute("DELETE FROM books WHERE id=?", (book_id,))
        for fid in file_ids: delete_file_row(conn, fid)
        delete_file_row(conn, b["cover_file_id"])
        conn.commit()
        return self.redirect("/admin?msg=Livro+exclu%C3%ADdo+com+os+arquivos.")
    def admin_delete_podcast(self, conn, pod_id):
        p = conn.execute("SELECT * FROM podcasts WHERE id=?", (pod_id,)).fetchone()
        if not p: return self.not_found()
        audio_ids = [e["audio_file_id"] for e in conn.execute(
            "SELECT audio_file_id FROM podcast_episodes WHERE podcast_id=?", (pod_id,))]
        conn.execute("DELETE FROM downloads WHERE episode_id IN "
                     "(SELECT id FROM podcast_episodes WHERE podcast_id=?)", (pod_id,))
        conn.execute("DELETE FROM podcasts WHERE id=?", (pod_id,))
        for fid in audio_ids: delete_file_row(conn, fid)
        delete_file_row(conn, p["cover_file_id"])
        conn.commit()
        return self.redirect("/admin?msg=Podcast+exclu%C3%ADdo+com+os+arquivos.")
    def admin_edit_book(self, conn, book_id, f, files):
        b = conn.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not b: return self.not_found()
        a = get_or_create_author(conn, f.get("author", "") or "Autor desconhecido")
        cover_id = b["cover_file_id"]; old_cover = cover_id
        if "cover" in files:
            cf, cdata = files["cover"]
            if not validate_upload(cf, cdata, IMAGE_EXTS, MAX_IMAGE):
                cover_id = store_file(conn, "capa", cf, cdata)
        year = int(f["year"]) if f.get("year", "").isdigit() else None
        conn.execute("""UPDATE books SET title=?, author_id=?, synopsis=?, language=?,
            year=?, publisher=?, isbn=?, cover_file_id=?, serie=? WHERE id=?""",
            (f.get("title", b["title"])[:200], a["id"], f.get("synopsis", "")[:4000],
             f.get("language", "Português")[:40], year, f.get("publisher", "")[:120],
             f.get("isbn", "")[:30], cover_id, f.get("serie", "")[:120], book_id))
        if cover_id != old_cover: delete_file_row(conn, old_cover)
        conn.execute("DELETE FROM book_categories WHERE book_id=?", (book_id,))
        cat = conn.execute("SELECT id FROM categories WHERE name=?", (f.get("category", ""),)).fetchone()
        if cat: conn.execute("INSERT OR IGNORE INTO book_categories VALUES(?,?)", (book_id, cat["id"]))
        if "bookfile" in files:
            fname, data = files["bookfile"]
            if not validate_upload(fname, data, BOOK_EXTS, MAX_BOOK):
                fmt = Path(fname).suffix[1:].upper()
                for r in conn.execute("SELECT file_id FROM book_files WHERE book_id=? AND format=?",
                                      (book_id, fmt)).fetchall():
                    conn.execute("DELETE FROM book_files WHERE book_id=? AND file_id=?", (book_id, r["file_id"]))
                    delete_file_row(conn, r["file_id"])
                fid = store_file(conn, "livro", fname, data)
                conn.execute("INSERT INTO book_files VALUES(?,?,?)", (book_id, fid, fmt))
        conn.commit()
        return self.redirect("/admin?msg=Livro+atualizado.")


def _faxina_periodica():
    """A cada 10 min: limpa temporarios p/ o volume nunca entupir."""
    import shutil as _sh
    while True:
        try:
            _limpar_conversoes()
            cache = DATA / "kindle"
            if cache.exists():
                arquivos = sorted(cache.iterdir(), key=lambda f: f.stat().st_mtime, reverse=True)
                total = 0
                for fp in arquivos:
                    total += fp.stat().st_size
                    if total > 80 * 1024 * 1024:
                        fp.unlink(missing_ok=True)
            if _sh.disk_usage(str(DATA)).free < 120 * 1024 * 1024:
                for pasta in (CONV_DIR, DATA / "kindle"):
                    if pasta.exists():
                        for fp in pasta.iterdir():
                            fp.unlink(missing_ok=True)
        except Exception:
            pass
        time.sleep(600)

def main():
    init_db()
    threading.Thread(target=_backup_diario, daemon=True).start()
    threading.Thread(target=_faxina_periodica, daemon=True).start()
    threading.Thread(target=_organizador_periodico, daemon=True).start()
    print(f"Partedemin Archiver em http://localhost:{PORT}")
    print("Conhecimento não deve encontrar barreiras.")
    _srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    _srv.daemon_threads = True
    _srv.request_queue_size = 128
    _srv.serve_forever()

if __name__ == "__main__":
    main()
