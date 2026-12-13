#!/usr/bin/env python3
"""Orçamento de impressão 3D a partir de um arquivo .3mf, .stl ou .gcode.

Ordem de preferência para descobrir gramas e horas:
  1. arquivo já fatiado (.gcode, ou .3mf do Bambu Studio/OrcaSlicer com fatiamento salvo): valores exatos do arquivo;
  2. fatiar com o PrusaSlicer (linha de comando), usando o perfil da impressora escolhida;
  3. estimativa pela geometria (volume e área da peça), quando não há fatiador disponível.

Depois aplica a mesma fórmula do Cotador 3D (material, máquina, falhas, mão de obra, extras e acréscimos).
Só usa a biblioteca padrão do Python.

Uso:  python3 orcar.py ARQUIVO [--impressora x2d] [--filamento "esun branco"] [--qtd 10] [--json saida.json]
      python3 orcar.py --listar      (mostra impressoras e filamentos cadastrados)
"""
import argparse
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from array import array

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NS = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
NSP = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}"
UNITS = {"micron": 0.001, "millimeter": 1.0, "centimeter": 10.0, "inch": 25.4, "foot": 304.8, "meter": 1000.0}
IDENT = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)


def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def num(v, d=None):
    try:
        if isinstance(v, list):
            v = v[0] if v else d
        if isinstance(v, str):
            v = v.strip().rstrip("%").replace(",", ".")
        return float(v)
    except (TypeError, ValueError):
        return d


# ---------------------------------------------------------------- transformações (convenção do 3MF: p' = p·R + t)
def parse_t(s, scale=1.0):
    try:
        v = [float(x) for x in (s or "").split()]
    except ValueError:
        return IDENT
    if len(v) != 12:
        return IDENT
    return tuple(v[:9]) + (v[9] * scale, v[10] * scale, v[11] * scale)


def compose(a, b):
    """Aplica a e depois b."""
    r = [0.0] * 12
    for i in range(3):
        for j in range(3):
            r[i * 3 + j] = sum(a[i * 3 + k] * b[k * 3 + j] for k in range(3))
    for j in range(3):
        r[9 + j] = sum(a[9 + k] * b[k * 3 + j] for k in range(3)) + b[9 + j]
    return tuple(r)


def tri_world(verts, tris, t, skip=None):
    """Triângulos em coordenadas do mundo, como array plano de 9 números por triângulo."""
    r0, r1, r2, r3, r4, r5, r6, r7, r8, t0, t1, t2 = t
    n = len(verts) // 3
    w = array("d", bytes(8 * len(verts)))
    for i in range(n):
        x, y, z = verts[3 * i], verts[3 * i + 1], verts[3 * i + 2]
        w[3 * i] = x * r0 + y * r3 + z * r6 + t0
        w[3 * i + 1] = x * r1 + y * r4 + z * r7 + t1
        w[3 * i + 2] = x * r2 + y * r5 + z * r8 + t2
    out = array("d")
    for k in range(len(tris) // 3):
        if skip and any(a <= k <= b for a, b in skip):
            continue
        for vi in (tris[3 * k], tris[3 * k + 1], tris[3 * k + 2]):
            out.extend(w[3 * vi:3 * vi + 3])
    return out


def mesh_stats(tri):
    vol = area = a_up = a_down = a_side = 0.0
    mn = [math.inf] * 3
    mx = [-math.inf] * 3
    for k in range(0, len(tri), 9):
        x1, y1, z1, x2, y2, z2, x3, y3, z3 = tri[k:k + 9]
        vol += (x1 * (y2 * z3 - z2 * y3) - y1 * (x2 * z3 - z2 * x3) + z1 * (x2 * y3 - y2 * x3)) / 6.0
        ux, uy, uz = x2 - x1, y2 - y1, z2 - z1
        vx, vy, vz = x3 - x1, y3 - y1, z3 - z1
        cx, cy, cz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        a = 0.5 * math.sqrt(cx * cx + cy * cy + cz * cz)
        area += a
        if a > 0:
            nz = 0.5 * cz / a
            if nz > 0.7:
                a_up += a
            elif nz < -0.7:
                a_down += a
            else:
                a_side += a
        for (x, y, z) in ((x1, y1, z1), (x2, y2, z2), (x3, y3, z3)):
            if x < mn[0]: mn[0] = x
            if y < mn[1]: mn[1] = y
            if z < mn[2]: mn[2] = z
            if x > mx[0]: mx[0] = x
            if y > mx[1]: mx[1] = y
            if z > mx[2]: mx[2] = z
    if not tri:
        mn = mx = [0.0, 0.0, 0.0]
    return {"volume": abs(vol), "area": area, "areaTopo": a_up, "areaFundo": a_down, "areaLados": a_side,
            "tamanho": [round(mx[i] - mn[i], 1) for i in range(3)], "min": mn, "max": mx, "triangulos": len(tri) // 9}


def write_stl(path, tri):
    mn_z = min(tri[2::3]) if tri else 0.0
    pk = struct.Struct("<12fH")
    body = bytearray()
    for k in range(0, len(tri), 9):
        t = tri[k:k + 9]
        ux, uy, uz = t[3] - t[0], t[4] - t[1], t[5] - t[2]
        vx, vy, vz = t[6] - t[0], t[7] - t[1], t[8] - t[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        ln = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
        body += pk.pack(nx / ln, ny / ln, nz / ln, t[0], t[1], t[2] - mn_z, t[3], t[4], t[5] - mn_z, t[6], t[7], t[8] - mn_z, 0)
    head = struct.pack("<I", len(tri) // 9) + bytes(body[:124])
    if any(b > 127 for b in head):
        with open(path, "wb") as f:
            f.write(b"binary STL orcamento-3mf".ljust(80, b" "))
            f.write(struct.pack("<I", len(tri) // 9))
            f.write(body)
        return
    # O PrusaSlicer considera o STL como texto quando os 128 bytes depois do cabeçalho não têm
    # nenhum byte acima de 127 (acontece com peças de medidas redondas); nesse caso grava em texto.
    with open(path, "w") as f:
        f.write("solid orcamento\n")
        for k in range(0, len(tri), 9):
            t = tri[k:k + 9]
            f.write("facet normal 0 0 0\nouter loop\n")
            for j in range(0, 9, 3):
                f.write(f"vertex {t[j]:.6f} {t[j + 1]:.6f} {t[j + 2] - mn_z:.6f}\n")
            f.write("endloop\nendfacet\n")
        f.write("endsolid orcamento\n")


# ---------------------------------------------------------------- leitura de arquivos
def read_stl(path):
    data = open(path, "rb").read()
    tri = array("d")
    if len(data) >= 84:
        n = struct.unpack_from("<I", data, 80)[0]
        if 84 + 50 * n == len(data):
            for i in range(n):
                tri.extend(struct.unpack_from("<9f", data, 84 + 50 * i + 12))
            return tri
    txt = data.decode("latin-1")
    vals = re.findall(r"vertex\s+([-+\deE.]+)\s+([-+\deE.]+)\s+([-+\deE.]+)", txt)
    for v in vals:
        tri.extend(float(x) for x in v)
    return tri


def ini_like(text):
    out = {}
    for line in text.splitlines():
        m = re.match(r"\s*;?\s*([A-Za-z0-9_\[\] ]+?)\s*=\s*(.*)$", line)
        if m:
            out[m.group(1).strip()] = m.group(2).strip()
    return out


def read_3mf(path):
    z = zipfile.ZipFile(path)
    names = set(z.namelist())
    res = {"instancias": [], "fatiado": None, "config": {}, "mesasConhecidas": False, "avisos": [], "origem": "3MF"}

    # já fatiado (Bambu Studio / OrcaSlicer)
    if "Metadata/slice_info.config" in names:
        try:
            root = ET.fromstring(z.read("Metadata/slice_info.config"))
            mesas = []
            for pl in root.iter("plate"):
                md = {m.get("key"): m.get("value") for m in pl.findall("metadata")}
                peso, seg = num(md.get("weight"), 0), num(md.get("prediction"), 0)
                if peso or seg:
                    objs = [o.get("name") or "" for o in pl.findall("object")]
                    fils = [{"tipo": f.get("type"), "cor": f.get("color"), "g": num(f.get("used_g"), 0)} for f in pl.findall("filament")]
                    mesas.append({"mesa": int(num(md.get("index"), len(mesas) + 1)), "gramas": peso, "segundos": seg,
                                  "pecas": max(1, len(objs)), "objetos": objs, "filamentos": fils})
            if mesas:
                res["fatiado"] = mesas
        except ET.ParseError:
            res["avisos"].append("Não consegui ler os dados de fatiamento salvos no arquivo.")

    # configurações do projeto (camada, paredes, preenchimento, suporte)
    if "Metadata/project_settings.config" in names:
        try:
            ps = json.loads(z.read("Metadata/project_settings.config"))
            res["config"] = {
                "camada": num(ps.get("layer_height")), "primeiraCamada": num(ps.get("initial_layer_print_height")),
                "paredes": num(ps.get("wall_loops")), "topo": num(ps.get("top_shell_layers")), "fundo": num(ps.get("bottom_shell_layers")),
                "preenchimento": num(ps.get("sparse_infill_density")), "suporte": str(ps.get("enable_support", "0")) in ("1", "true"),
                "material": (ps.get("filament_type") or [None])[0] if isinstance(ps.get("filament_type"), list) else ps.get("filament_type"),
                "impressoraProjeto": ps.get("printer_model") or ps.get("printer_settings_id"),
                "cores": len(ps.get("filament_colour") or []) if isinstance(ps.get("filament_colour"), list) else 1,
            }
            res["origem"] = "projeto do Bambu Studio/OrcaSlicer"
        except (ValueError, TypeError):
            pass
    elif "Metadata/Slic3r_PE.config" in names:
        ps = ini_like(z.read("Metadata/Slic3r_PE.config").decode("utf-8", "ignore"))
        res["config"] = {
            "camada": num(ps.get("layer_height")), "primeiraCamada": num(ps.get("first_layer_height")),
            "paredes": num(ps.get("perimeters")), "topo": num(ps.get("top_solid_layers")), "fundo": num(ps.get("bottom_solid_layers")),
            "preenchimento": num(ps.get("fill_density")), "suporte": ps.get("support_material") == "1",
            "material": ps.get("filament_type"), "impressoraProjeto": ps.get("printer_model"),
        }
        res["origem"] = "projeto do PrusaSlicer"

    # partes que não são peça (modificadores, bloqueadores) e mesas do Bambu/Orca
    skip_parts, obj_names, plate_of = {}, {}, {}
    if "Metadata/model_settings.config" in names:
        try:
            ms = ET.fromstring(z.read("Metadata/model_settings.config"))
            for ob in ms.findall("object"):
                oid = ob.get("id")
                for md in ob.findall("metadata"):
                    if md.get("key") == "name":
                        obj_names[oid] = md.get("value")
                for part in ob.findall("part"):
                    if part.get("subtype", "normal_part") != "normal_part":
                        skip_parts.setdefault(oid, set()).add(part.get("id"))
            for pl in ms.findall("plate"):
                pid = None
                for md in pl.findall("metadata"):
                    if md.get("key") == "plater_id":
                        pid = int(num(md.get("value"), 0))
                for mi in pl.findall("model_instance"):
                    md = {m.get("key"): m.get("value") for m in mi.findall("metadata")}
                    plate_of.setdefault(md.get("object_id"), []).append((int(num(md.get("instance_id"), 0)), pid))
            res["mesasConhecidas"] = bool(plate_of)
        except ET.ParseError:
            pass
    prusa_skip = {}
    if "Metadata/Slic3r_PE_model.config" in names:
        try:
            pm = ET.fromstring(z.read("Metadata/Slic3r_PE_model.config"))
            for ob in pm.findall("object"):
                for md in ob.findall("metadata"):
                    if md.get("type") == "object" and md.get("key") == "name":
                        obj_names[ob.get("id")] = md.get("value")
                for vol in ob.findall("volume"):
                    meta = {m.get("key"): m.get("value") for m in vol.findall("metadata")}
                    if meta.get("modifier") == "1" or meta.get("volume_type") in ("ParameterModifier", "NegativeVolume", "SupportBlocker", "SupportEnforcer"):
                        prusa_skip.setdefault(ob.get("id"), []).append((int(vol.get("firstid", 0)), int(vol.get("lastid", -1))))
        except ET.ParseError:
            pass

    root_path = "3D/3dmodel.model"
    if "_rels/.rels" in names:
        try:
            for rel in ET.fromstring(z.read("_rels/.rels")):
                if "3dmodel" in (rel.get("Type") or ""):
                    root_path = rel.get("Target", root_path).lstrip("/")
        except ET.ParseError:
            pass
    models = {}

    def load(p):
        p = (p or root_path).lstrip("/")
        if p not in models:
            if p not in names:
                models[p] = ({}, [], 1.0)
                return models[p]
            tree = ET.fromstring(z.read(p))
            sc = UNITS.get(tree.get("unit", "millimeter"), 1.0)
            objs = {}
            resources = tree.find(NS + "resources")
            for o in (resources.findall(NS + "object") if resources is not None else []):
                oid, mesh = o.get("id"), o.find(NS + "mesh")
                if mesh is not None:
                    vs, ts = array("d"), array("i")
                    vt = mesh.find(NS + "vertices")
                    for v in (vt if vt is not None else []):
                        vs.extend((float(v.get("x")) * sc, float(v.get("y")) * sc, float(v.get("z")) * sc))
                    tt = mesh.find(NS + "triangles")
                    for t in (tt if tt is not None else []):
                        ts.extend((int(t.get("v1")), int(t.get("v2")), int(t.get("v3"))))
                    objs[oid] = {"tipo": o.get("type", "model"), "nome": o.get("name", ""), "mesh": (vs, ts)}
                else:
                    comps = []
                    cs = o.find(NS + "components")
                    for c in (cs if cs is not None else []):
                        comps.append((c.get("objectid"), parse_t(c.get("transform"), sc), c.get(NSP + "path") or p))
                    objs[oid] = {"tipo": o.get("type", "model"), "nome": o.get("name", ""), "comps": comps}
            build = []
            b = tree.find(NS + "build")
            for it in (b if b is not None else []):
                if it.get("printable") == "0":
                    continue
                build.append((it.get("objectid"), parse_t(it.get("transform"), sc), it.get(NSP + "path") or p))
            models[p] = (objs, build, sc)
        return models[p]

    def expand(p, oid, t, out, top_id=None, depth=0):
        objs = load(p)[0]
        o = objs.get(oid)
        if not o or depth > 12 or o["tipo"] in ("support", "other"):
            return
        if "mesh" in o:
            out.append(tri_world(o["mesh"][0], o["mesh"][1], t, prusa_skip.get(oid) if depth == 0 else None))
            return
        for cid, ct, cp in o["comps"]:
            if depth == 0 and cid in skip_parts.get(oid, set()):
                continue
            expand(cp, cid, compose(ct, t), out, top_id, depth + 1)

    _, build, _ = load(root_path)
    seen = {}
    for oid, t, p in build:
        parts = []
        expand(p, oid, t, parts)
        tri = array("d")
        for a in parts:
            tri.extend(a)
        if not tri:
            continue
        k = seen.get(oid, 0)
        seen[oid] = k + 1
        mesa = None
        if oid in plate_of:
            lst = sorted(plate_of[oid])
            mesa = lst[k][1] if k < len(lst) else lst[-1][1]
        nome = obj_names.get(oid) or load(p)[0].get(oid, {}).get("nome") or f"Objeto {oid}"
        res["instancias"].append({"nome": nome, "objeto": oid, "mesa": mesa, "tri": tri})
    return res


def read_gcode_text(text):
    def hms(s):
        tot = 0
        for v, u in re.findall(r"(\d+(?:\.\d+)?)\s*([dhms])", s):
            tot += float(v) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u]
        return tot
    g = seg = None
    for pat in (r";\s*total filament weight \[g\]\s*:\s*([\d.]+)", r";\s*total filament used \[g\]\s*=\s*([\d.]+)", r";\s*filament used \[g\]\s*=\s*([\d.,\s]+)"):
        m = re.search(pat, text)
        if m:
            g = sum(float(x) for x in re.findall(r"[\d.]+", m.group(1)))
            break
    for pat in (r";\s*total estimated time\s*:\s*([^\n;]+)", r";\s*estimated printing time \(normal mode\)\s*=\s*([^\n]+)", r";\s*model printing time\s*:\s*([^;\n]+)"):
        m = re.search(pat, text)
        if m:
            seg = hms(m.group(1))
            break
    if seg is None:
        m = re.search(r";TIME:(\d+)", text)
        if m:
            seg = float(m.group(1))
    if not g:
        # sem peso no arquivo (densidade não configurada no fatiador): converte o volume com PLA (1,24 g/cm³)
        m = re.search(r";\s*(?:total )?filament used \[cm3\]\s*=\s*([\d.,\s]+)", text)
        mm = re.search(r";\s*(?:total )?filament used \[mm\]\s*=\s*([\d.,\s]+)", text)
        mc = re.search(r";Filament used:\s*([\d.]+)m", text)
        if m:
            g = sum(float(x) for x in re.findall(r"[\d.]+", m.group(1))) * 1.24
        elif mm:
            g = sum(float(x) for x in re.findall(r"[\d.]+", mm.group(1))) * math.pi * (1.75 / 2) ** 2 / 1000 * 1.24
        elif mc:
            g = float(mc.group(1)) * 1000 * math.pi * (1.75 / 2) ** 2 / 1000 * 1.24
    return g, seg


def read_gcode(path):
    with open(path, "rb") as f:
        data = f.read()
    text = (data[:300000] + b"\n" + data[-300000:]).decode("utf-8", "ignore")
    return read_gcode_text(text)


# ---------------------------------------------------------------- fatiador (PrusaSlicer)
def find_slicer():
    for name in ("prusa-slicer", "prusa-slicer-console", "PrusaSlicer"):
        p = shutil.which(name)
        if p:
            return p
    return None


def make_ini(imp, proc, dens, path):
    v, a = imp["velocidades"], imp["aceleracoes"]
    w, d = imp["mesa"]
    nz = imp.get("bico", 0.4)
    cfg = {
        "bed_shape": f"0x0,{w}x0,{w}x{d},0x{d}", "max_print_height": imp["altura"], "nozzle_diameter": nz,
        "gcode_flavor": "marlin2", "machine_limits_usage": "time_estimate_only",
        "machine_max_acceleration_extruding": a["maxima"], "machine_max_acceleration_retracting": 5000,
        "machine_max_acceleration_travel": a["maxima"], "machine_max_acceleration_x": a["maxima"], "machine_max_acceleration_y": a["maxima"],
        "machine_max_acceleration_z": 500, "machine_max_acceleration_e": 5000,
        "machine_max_feedrate_x": max(500, v["deslocamento"]), "machine_max_feedrate_y": max(500, v["deslocamento"]), "machine_max_feedrate_z": 20,
        "machine_max_feedrate_e": 50, "machine_max_jerk_x": 9, "machine_max_jerk_y": 9, "machine_max_jerk_z": 3, "machine_max_jerk_e": 2.5,
        "start_gcode": "G28", "end_gcode": "M84", "use_relative_e_distances": 1, "layer_gcode": "G92 E0",
        "layer_height": proc["camada"], "first_layer_height": proc["primeiraCamada"], "perimeters": int(proc["paredes"]),
        "top_solid_layers": int(proc["topo"]), "bottom_solid_layers": int(proc["fundo"]),
        "fill_density": f"{proc['preenchimento']:g}%", "fill_pattern": proc.get("padraoPreenchimento", "grid"),
        "support_material": 1 if proc["suporte"] else 0, "support_material_auto": 1, "support_material_threshold": 0,
        "skirts": 0, "brim_width": 0, "complete_objects": 0, "wipe_tower": 0,
        "extrusion_width": 0.45, "perimeter_extrusion_width": 0.45, "external_perimeter_extrusion_width": 0.42,
        "infill_extrusion_width": 0.45, "solid_infill_extrusion_width": 0.45, "top_infill_extrusion_width": 0.42,
        "first_layer_extrusion_width": 0.5, "support_material_extrusion_width": 0.42,
        "external_perimeter_speed": v["paredeExterna"], "perimeter_speed": v["paredeInterna"], "small_perimeter_speed": v["paredeExterna"],
        "infill_speed": v["preenchimento"], "solid_infill_speed": v["solido"], "top_solid_infill_speed": v["topo"],
        "support_material_speed": v["suporte"], "support_material_interface_speed": "80%", "bridge_speed": v["ponte"],
        "gap_fill_speed": v["paredeExterna"], "travel_speed": v["deslocamento"], "travel_speed_z": 12, "first_layer_speed": v["primeiraCamada"],
        "default_acceleration": a["padrao"], "external_perimeter_acceleration": a["paredeExterna"], "perimeter_acceleration": a["padrao"],
        "infill_acceleration": a["preenchimento"], "solid_infill_acceleration": a["padrao"], "top_solid_infill_acceleration": a["paredeExterna"],
        "bridge_acceleration": 1000, "travel_acceleration": a["deslocamento"], "first_layer_acceleration": a["primeiraCamada"],
        "max_volumetric_speed": imp.get("vazaoMaxima", 20), "filament_max_volumetric_speed": imp.get("vazaoMaxima", 20),
        "filament_diameter": 1.75, "filament_density": dens, "filament_cost": 0,
        "temperature": 220, "first_layer_temperature": 220, "bed_temperature": 60, "first_layer_bed_temperature": 60,
        "cooling": 1, "slowdown_below_layer_time": 4, "min_print_speed": 20,
        "retract_length": 0.8, "retract_speed": 40, "retract_lift": 0.2,
    }
    with open(path, "w") as f:
        for k, val in cfg.items():
            f.write(f"{k} = {val}\n")


def run_slicer(slicer, ini, stls, out, arrange):
    cmd = [slicer, "--export-gcode", "--load", ini, "--output", out]
    if len(stls) > 1:
        cmd.append("--merge")  # organiza as peças numa mesa e fatia juntas
    if not arrange:
        cmd.append("--dont-arrange")
    cmd += stls
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=900, env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired:
        return None, None, "o fatiador demorou mais de 15 minutos"
    if p.returncode != 0 or not os.path.exists(out):
        msg = (p.stderr or p.stdout or "").strip().splitlines()
        return None, None, (msg[-1] if msg else f"código {p.returncode}")
    g, s = read_gcode(out)
    if g is None or s is None:
        return None, None, "não encontrei peso/tempo no G-code gerado"
    return g, s, None


# ---------------------------------------------------------------- estimativa pela geometria (sem fatiador)
def estimate(st, imp, proc, dens):
    lw = 0.45
    parede = st["areaLados"] * proc["paredes"] * lw
    topo = st["areaTopo"] * proc["topo"] * proc["camada"]
    fundo = st["areaFundo"] * proc["fundo"] * proc["camada"]
    casca = min(st["volume"], parede + topo + fundo)
    miolo = max(0.0, st["volume"] - casca) * proc["preenchimento"] / 100.0
    mat = (casca + miolo) * 1.03
    if proc["suporte"]:
        mat *= 1.15
    camadas = max(1.0, st["tamanho"][2] / proc["camada"])
    seg = mat / imp.get("vazaoMedia", 16.0) + camadas * 2.9  # calibrado contra o PrusaSlicer
    return mat / 1000.0 * dens, seg


def estimate_group(insts, imp, proc, dens):
    """Várias peças na mesma mesa: as camadas são compartilhadas, então o tempo por camada conta uma vez."""
    g = s = 0.0
    for inst in insts:
        g1, s1 = estimate(inst["st"], imp, proc, dens)
        g += g1
        s += s1 - max(1.0, inst["st"]["tamanho"][2] / proc["camada"]) * 2.9
    alt = max(x["st"]["tamanho"][2] for x in insts)
    return g, s + max(1.0, alt / proc["camada"]) * 2.9


# ---------------------------------------------------------------- preços (mesma conta do Cotador 3D)
def preco(cfg, imp_custo, fil, G, H, Q, M, extras):
    kg = fil["precoRolo"] / (fil["pesoRolo"] / 1000.0) if fil and fil.get("pesoRolo") else cfg["precoPadrao"]
    mat_base = G / 1000.0 * kg
    sobra = mat_base * cfg["sobra"] / 100.0
    material = mat_base + sobra
    if imp_custo:
        energia = imp_custo["potencia"] / 1000.0 * cfg["tarifa"]
        dep = (imp_custo["valor"] + imp_custo.get("acessorios", 0)) / imp_custo["vida"] if imp_custo.get("vida") else 0
        taxa = energia + dep + imp_custo.get("manut", 0)
    else:
        energia = dep = taxa = 0
    maquina = H * taxa
    falha = (material + maquina) * cfg["falha"] / 100.0
    mo_min = cfg["setupMin"] * M + cfg["acabMin"] * Q + cfg["atendMin"]
    mo = mo_min / 60.0 * cfg["maoObra"]
    ext = extras["embalagem"] + extras["insumos"] + extras["licenca"]
    custo = material + maquina + falha + mo + ext
    precos = [{"acrescimo": m, "margem": round(m / (100 + m) * 100, 1), "total": round(custo * (1 + m / 100.0), 2),
               "porPeca": round(custo * (1 + m / 100.0) / Q, 2) if Q else None, "lucro": round(custo * m / 100.0, 2)} for m in cfg["margens"]]
    return {"precoKg": round(kg, 2), "material": round(material, 2), "sobra": round(sobra, 2), "maquina": round(maquina, 2),
            "energiaH": round(energia, 3), "depreciacaoH": round(dep, 3), "maquinaH": round(taxa, 3), "falhas": round(falha, 2),
            "maoDeObra": round(mo, 2), "maoDeObraMin": round(mo_min, 1), "extras": round(ext, 2), "custo": round(custo, 2),
            "custoPorPeca": round(custo / Q, 2) if Q else None, "precos": precos}


def brl(v):
    s = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return "R$ " + s


def hfmt(h):
    m = int(round(h * 60))
    return f"{m // 60}h{m % 60:02d}"


# ---------------------------------------------------------------- principal
def main():
    ap = argparse.ArgumentParser(description="Orçamento de impressão 3D a partir de .3mf/.stl/.gcode")
    ap.add_argument("arquivo", nargs="?")
    ap.add_argument("--impressora", help="x2d, qidi, hicombo, c5pro (ou parte do nome)")
    ap.add_argument("--filamento", help="número ou parte do nome do filamento cadastrado (ex.: 3, 'esun branco')")
    ap.add_argument("--preco-kg", type=float, help="preço do filamento por kg, no lugar do cadastrado")
    ap.add_argument("--material", help="PLA, PETG, ABS… (só para a densidade)")
    ap.add_argument("--qtd", type=int, default=1, help="quantas vezes o arquivo inteiro será impresso (padrão 1)")
    ap.add_argument("--pecas", type=float, help="número de peças por impressão do arquivo, se for diferente do contado")
    ap.add_argument("--mesas", type=float, help="número de mesas por impressão do arquivo, se for diferente do calculado")
    ap.add_argument("--camada", type=float)
    ap.add_argument("--paredes", type=int)
    ap.add_argument("--preenchimento", type=float, help="em %%")
    sup = ap.add_mutually_exclusive_group()
    sup.add_argument("--suporte", dest="suporte", action="store_true", default=None)
    sup.add_argument("--sem-suporte", dest="suporte", action="store_false")
    ap.add_argument("--embalagem", type=float, default=0.0)
    ap.add_argument("--insumos", type=float, default=0.0)
    ap.add_argument("--licenca", type=float, default=0.0)
    ap.add_argument("--acrescimo", type=float, help="destacar este acréscimo (%%) na mensagem; padrão é o 2º da lista")
    ap.add_argument("--refatiar", action="store_true", help="ignorar o fatiamento salvo no arquivo e fatiar de novo")
    ap.add_argument("--sem-fatiador", action="store_true", help="forçar a estimativa pela geometria")
    ap.add_argument("--config", help="JSON do cotador (config + filamentos) no lugar de dados/cotador.json")
    ap.add_argument("--json", help="gravar o resultado completo neste arquivo")
    ap.add_argument("--listar", action="store_true", help="listar impressoras e filamentos e sair")
    a = ap.parse_args()

    real = os.path.join(BASE, "dados", "cotador.json")
    exemplo = not a.config and not os.path.exists(real)
    dados = json.load(open(a.config or (real if not exemplo else os.path.join(BASE, "dados", "cotador.exemplo.json"))))
    perf = json.load(open(os.path.join(BASE, "dados", "impressoras.json")))
    cfg, fils = dados["config"], dados.get("filamentos", [])

    if a.listar:
        print("Impressoras:")
        for k, v in perf["impressoras"].items():
            print(f"  {k:8s} {v['nome']}  (mesa {v['mesa'][0]}x{v['mesa'][1]}x{v['altura']})")
        print("Filamentos:")
        for f in sorted(fils, key=lambda x: x.get("n", 0)):
            print(f"  {f.get('n', ''):>3}  {f['marca']} · {f['material']} · {f['cor']}  {brl(f['precoRolo'] / (f['pesoRolo'] / 1000))}/kg")
        print(f"  (sem filamento: preço padrão {brl(cfg['precoPadrao'])}/kg)")
        return
    if not a.arquivo:
        ap.error("informe o arquivo")

    # impressora
    chave = perf.get("padrao", "x2d")
    if a.impressora:
        q = norm(a.impressora)
        cand = [k for k, v in perf["impressoras"].items() if q == k or q in norm(v["nome"]) or any(q == norm(x) or q in norm(x) for x in v.get("apelidos", []))]
        if not cand:
            sys.exit(f"Impressora '{a.impressora}' não encontrada. Opções: {', '.join(perf['impressoras'])}")
        chave = cand[0]
    imp = perf["impressoras"][chave]
    imp_custo = next((i for i in cfg["impressoras"] if i["id"] == imp.get("custoId", chave)), None) or \
        next((i for i in cfg["impressoras"] if norm(i["nome"]) in norm(imp["nome"])), None)

    # filamento
    fil = None
    if a.preco_kg:
        fil = {"marca": "Informado", "material": a.material or "", "cor": "", "precoRolo": a.preco_kg, "pesoRolo": 1000}
    elif a.filamento:
        q = norm(a.filamento)
        if q.isdigit():
            fil = next((f for f in fils if str(f.get("n")) == q), None)
        if not fil:
            palavras = q.split()
            cand = [f for f in fils if all(w in norm(f"{f['marca']} {f['material']} {f['cor']}") for w in palavras)]
            fil = cand[0] if cand else None
        if not fil:
            sys.exit(f"Filamento '{a.filamento}' não encontrado. Use --listar para ver os cadastrados.")

    avisos = []
    if exemplo:
        avisos.append("ATENÇÃO: usei os custos de EXEMPLO (falta dados/cotador.json). O preço não vale até cadastrar os custos reais.")
    ext = os.path.splitext(a.arquivo)[1].lower()
    info = {"instancias": [], "fatiado": None, "config": {}, "mesasConhecidas": False, "avisos": [], "origem": ext.lstrip(".").upper()}
    if ext == ".3mf":
        info = read_3mf(a.arquivo)
    elif ext == ".stl":
        info["instancias"] = [{"nome": os.path.splitext(os.path.basename(a.arquivo))[0], "objeto": "1", "mesa": None, "tri": read_stl(a.arquivo)}]
    elif ext in (".gcode", ".gco", ".g"):
        g, s = read_gcode(a.arquivo)
        if g is None or s is None:
            sys.exit("Não encontrei peso e tempo nos comentários deste G-code.")
        info["fatiado"] = [{"mesa": 1, "gramas": g, "segundos": s, "pecas": 1, "objetos": [], "filamentos": []}]
    else:
        sys.exit("Formato não suportado. Envie .3mf, .stl ou .gcode.")
    avisos += info["avisos"]

    # processo: padrão < projeto < pedido
    proc = dict(perf["processo"])
    pc = info.get("config") or {}
    for k in ("camada", "primeiraCamada", "paredes", "topo", "fundo", "preenchimento"):
        if pc.get(k):
            proc[k] = pc[k]
    if "suporte" in pc:
        proc["suporte"] = pc["suporte"]
    for k in ("camada", "paredes", "preenchimento"):
        if getattr(a, k) is not None:
            proc[k] = getattr(a, k)
    if a.suporte is not None:
        proc["suporte"] = a.suporte
    material = (a.material or (fil or {}).get("material") or pc.get("material") or "PLA").upper()
    dens = next((v for k, v in perf["densidades"].items() if k in material), 1.24)

    modo, mesas_res, pecas_det = None, [], []
    usar_fatiado = info["fatiado"] and not a.refatiar
    if info["fatiado"] and a.refatiar and not info["instancias"]:
        avisos.append("O arquivo só tem o G-code; usei o fatiamento salvo mesmo com --refatiar.")
        usar_fatiado = True
    if usar_fatiado:
        modo = "fatiado"
        for m in info["fatiado"]:
            mesas_res.append({"mesa": m["mesa"], "gramas": m["gramas"], "horas": m["segundos"] / 3600.0, "pecas": m["pecas"],
                              "objetos": m["objetos"], "filamentos": m["filamentos"]})
        if pc.get("impressoraProjeto"):
            avisos.append(f"Fatiado no arquivo para: {pc['impressoraProjeto']}. O tempo vale para essa impressora.")
        fil_tipos = {f["tipo"] for m in info["fatiado"] for f in m["filamentos"] if f.get("g")}
        if len(fil_tipos) > 1 or sum(1 for m in info["fatiado"] for f in m["filamentos"] if f.get("g")) > len(info["fatiado"]):
            avisos.append("Impressão com mais de um filamento: o peso inclui as trocas de cor (purga).")
    else:
        if not info["instancias"]:
            sys.exit("Não encontrei nenhuma peça no arquivo.")
        for inst in info["instancias"]:
            inst["st"] = mesh_stats(inst["tri"])
            tz = inst["st"]["tamanho"]
            w, d = imp["mesa"]
            if (max(tz[0], tz[1]) > max(w, d) or min(tz[0], tz[1]) > min(w, d) or tz[2] > imp["altura"]):
                avisos.append(f"'{inst['nome']}' ({tz[0]}x{tz[1]}x{tz[2]} mm) não cabe na {imp['nome']} ({w}x{d}x{imp['altura']}).")
        if (pc.get("cores") or 1) > 1:
            avisos.append("O projeto usa mais de uma cor: a purga das trocas de cor não entra na conta (pode somar bastante peso).")
        slicer = None if a.sem_fatiador else find_slicer()
        grupos = {}
        if info["mesasConhecidas"]:
            for inst in info["instancias"]:
                grupos.setdefault(inst["mesa"] or 0, []).append(inst)
        else:
            grupos[1] = info["instancias"]
        tmp = tempfile.mkdtemp(prefix="orcar-")
        try:
            if slicer:
                ini = os.path.join(tmp, "perfil.ini")
                make_ini(imp, proc, dens, ini)
                modo = "fatiador"
                for gid, insts in sorted(grupos.items()):
                    stls = []
                    for i, inst in enumerate(insts):
                        pth = os.path.join(tmp, f"m{gid}_{i}.stl")
                        write_stl(pth, inst["tri"])
                        stls.append(pth)
                    g, s, err = run_slicer(slicer, ini, stls, os.path.join(tmp, f"m{gid}.gcode"), True)
                    if err is None:
                        mesas_res.append({"mesa": gid, "gramas": g, "horas": s / 3600.0, "pecas": len(insts), "objetos": [x["nome"] for x in insts]})
                        continue
                    # não coube junto: fatia cada peça e agrupa depois
                    soma_g = soma_s = 0.0
                    for i, inst in enumerate(insts):
                        g1, s1, err1 = run_slicer(slicer, ini, [stls[i]], os.path.join(tmp, f"m{gid}_{i}.gcode"), True)
                        if err1:
                            g1, s1 = estimate(inst["st"], imp, proc, dens)
                            avisos.append(f"'{inst['nome']}': fatiador falhou ({err1}); usei estimativa pela geometria.")
                            modo = "misto"
                        soma_g += g1
                        soma_s += s1
                    area = sum(x["st"]["tamanho"][0] * x["st"]["tamanho"][1] * 1.2 for x in insts)
                    n_mesas = max(1, math.ceil(area / (imp["mesa"][0] * imp["mesa"][1] * 0.8))) if not info["mesasConhecidas"] else 1
                    mesas_res.append({"mesa": gid, "gramas": soma_g, "horas": soma_s / 3600.0, "pecas": len(insts),
                                      "objetos": [x["nome"] for x in insts], "mesasEstimadas": n_mesas})
            else:
                modo = "estimativa"
                for gid, insts in sorted(grupos.items()):
                    g, s = estimate_group(insts, imp, proc, dens)
                    area = sum(x["st"]["tamanho"][0] * x["st"]["tamanho"][1] * 1.2 for x in insts)
                    n_mesas = max(1, math.ceil(area / (imp["mesa"][0] * imp["mesa"][1] * 0.8))) if not info["mesasConhecidas"] else 1
                    mesas_res.append({"mesa": gid, "gramas": g, "horas": s / 3600.0, "pecas": len(insts), "objetos": [x["nome"] for x in insts],
                                      "mesasEstimadas": n_mesas})
                if proc["suporte"]:
                    avisos.append("Suporte estimado como +15% de material.")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        for inst in info["instancias"]:
            pecas_det.append({"nome": inst["nome"], "tamanhoMm": inst["st"]["tamanho"], "volumeCm3": round(inst["st"]["volume"] / 1000, 2)})

    # ajustes da impressora e totais
    fator_t = imp.get("fatorTempo", 1.0) if modo != "fatiado" else 1.0
    fator_g = imp.get("fatorPeso", 1.0) if modo != "fatiado" else 1.0
    inicio_h = imp.get("inicioMin", 0) / 60.0 if modo != "fatiado" else 0.0
    G1 = sum(m["gramas"] for m in mesas_res) * fator_g
    M1 = sum(m.get("mesasEstimadas", 1) for m in mesas_res)
    H1 = sum(m["horas"] for m in mesas_res) * fator_t + inicio_h * M1
    Q1 = sum(m["pecas"] for m in mesas_res)
    if a.pecas:
        Q1 = a.pecas
    if a.mesas:
        M1 = a.mesas
    n = max(1, a.qtd)
    G, H, Q, M = G1 * n, H1 * n, Q1 * n, M1 * n
    if n > 1 and M1 == 1 and pecas_det and not a.mesas:
        # várias cópias de um arquivo de uma mesa: quantas cabem por mesa (ocupando ~80% da área)
        pegada = sum(p["tamanhoMm"][0] * p["tamanhoMm"][1] * 1.2 for p in pecas_det)
        por_mesa = max(1, int(imp["mesa"][0] * imp["mesa"][1] * 0.8 // pegada)) if pegada else 1
        M = math.ceil(n / por_mesa)
        H = H - inicio_h * (M1 * n - M)  # aquecimento/calibração só uma vez por mesa
        if por_mesa > 1:
            avisos.append(f"Cabem cerca de {por_mesa} cópias por mesa na {imp['nome']}: {n} cópias = {M} mesa{'s' if M > 1 else ''}.")
    elif n > 1 and modo == "fatiado":
        avisos.append(f"Contei {M:g} mesas ({M1:g} × {n}). Se couberem mais cópias por mesa, informe --mesas.")
    extras = {"embalagem": a.embalagem, "insumos": a.insumos, "licenca": a.licenca}
    custo = preco(cfg, imp_custo, fil, G, H, Q, M, extras)

    modo_txt = {"fatiado": "exato: fatiamento salvo no próprio arquivo",
                "fatiador": "fatiado agora com o PrusaSlicer, perfil aproximado da impressora (diferença típica de ±10–15% no tempo)",
                "misto": "parte fatiada com o PrusaSlicer, parte estimada pela geometria",
                "estimativa": "estimativa pela geometria, sem fatiador (pode errar ±20–30%; confirme no fatiador antes de fechar)"}[modo]
    if modo != "fatiado":
        avisos.append(f"Configuração usada: camada {proc['camada']:g} mm, {int(proc['paredes'])} paredes, {proc['preenchimento']:g}% de preenchimento, "
                      f"{'com' if proc['suporte'] else 'sem'} suporte.")
    if not imp_custo:
        avisos.append(f"A impressora {imp['nome']} não está nos custos do cotador; custo de máquina ficou zero.")

    idx = 1 if len(cfg["margens"]) > 1 else 0
    if a.acrescimo is not None:
        idx = min(range(len(cfg["margens"])), key=lambda i: abs(cfg["margens"][i] - a.acrescimo))
    fil_nome = f"{fil['marca']} · {fil['material']} · {fil['cor']}".strip(" ·") if fil else f"preço padrão ({brl(cfg['precoPadrao'])}/kg)"
    res = {"arquivo": os.path.basename(a.arquivo), "origem": info.get("origem"), "modo": modo, "modoDescricao": modo_txt,
           "impressora": imp["nome"], "filamento": fil_nome, "material": material, "processo": proc, "quantidadeArquivo": n,
           "mesasDetalhe": [{k: (round(v, 3) if isinstance(v, float) else v) for k, v in m.items()} for m in mesas_res],
           "pecasDetalhe": pecas_det,
           "totais": {"gramas": round(G, 1), "horas": round(H, 2), "pecas": Q, "mesas": M},
           "custos": custo, "acrescimoDestaque": cfg["margens"][idx], "avisos": avisos}

    # para o cotador: uma mesa típica (média) — usado em "Salvar como produto"/histórico
    res["paraCotador"] = {"g": round(G / M, 2), "h": round(H / M, 3), "q": round(Q / M, 2), "mesas": M}

    p = custo["precos"][idx]
    nome_peca = re.sub(r"(\.gcode)?\.(3mf|stl|gcode|gco|g)$", "", res["arquivo"], flags=re.I)
    res["mensagemCliente"] = (f"{nome_peca} — {int(Q) if Q == int(Q) else Q} peça{'s' if Q != 1 else ''}\n"
                              f"Valor: {brl(p['total'])}" + (f" ({brl(p['porPeca'])} por peça)" if Q > 1 else "") +
                              f"\nTempo de impressão: {hfmt(H)}")

    if a.json:
        with open(a.json, "w") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)

    # relatório
    L = []
    L.append(f"## Orçamento — {res['arquivo']}")
    L.append(f"Modo: {modo_txt}")
    L.append(f"Impressora: {imp['nome']} · Filamento: {fil_nome}")
    L.append("")
    L.append("| Mesa | Peças | Gramas | Tempo |")
    L.append("|---|---:|---:|---:|")
    for m in mesas_res:
        extra = f" ({m['mesasEstimadas']} mesas)" if m.get("mesasEstimadas", 1) > 1 else ""
        L.append(f"| {m['mesa']}{extra} | {m['pecas']} | {m['gramas'] * fator_g:.1f} g | {hfmt(m['horas'] * fator_t)} |")
    L.append(f"| **Total{' × ' + str(n) if n > 1 else ''}** | **{Q:g}** | **{G:.1f} g** | **{hfmt(H)}** |")
    if inicio_h:
        L.append(f"(inclui {imp.get('inicioMin')} min de aquecimento/calibração por mesa)")
    L.append("")
    L.append(f"**Custo: {brl(custo['custo'])}** ({brl(custo['custoPorPeca'] or 0)} por peça)")
    L.append(f"- Material: {brl(custo['material'])} ({G:.1f} g × {brl(custo['precoKg'])}/kg + {cfg['sobra']:g}% de sobra)")
    L.append(f"- Máquina: {brl(custo['maquina'])} ({H:.2f} h × {brl(custo['maquinaH'])}/h)")
    L.append(f"- Falhas: {brl(custo['falhas'])} ({cfg['falha']:g}%)")
    L.append(f"- Mão de obra: {brl(custo['maoDeObra'])} ({custo['maoDeObraMin']:g} min: {cfg['setupMin']:g}/mesa × {M:g} + {cfg['acabMin']:g}/peça × {Q:g} + {cfg['atendMin']:g} de atendimento)")
    if custo["extras"]:
        L.append(f"- Embalagem, insumos e licença: {brl(custo['extras'])}")
    L.append("")
    L.append("| Acréscimo | Preço | Por peça | Lucro |")
    L.append("|---|---:|---:|---:|")
    for i, pr in enumerate(custo["precos"]):
        mk = " ←" if i == idx else ""
        L.append(f"| +{pr['acrescimo']:g}% (margem {pr['margem']:g}%){mk} | {brl(pr['total'])} | {brl(pr['porPeca'] or 0)} | {brl(pr['lucro'])} |")
    if avisos:
        L.append("")
        L.append("Observações:")
        for w in avisos:
            L.append(f"- {w}")
    L.append("")
    L.append("Mensagem para o cliente:")
    L.append("```")
    L.append(res["mensagemCliente"])
    L.append("```")
    print("\n".join(L))


if __name__ == "__main__":
    main()
