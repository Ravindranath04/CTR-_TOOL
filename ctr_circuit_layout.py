"""Relay-rack circuit layout generator.

Reads the circuit workbook (Rack_Header, Power_Groups, Relay_Strip, Rack_Blocks,
Circuit_Settings) and draws the fixed circuit design (B24V hooks, N24V tubes,
relay strip, blocks) into a DXF that reuses the uploaded title-block template.

All geometry is built in "relay-cell" units (1.0 = width of one relay) and then
scaled to fit the template's drawing area.

"""

import math

import pandas as pd
import ezdxf
from ezdxf import units, bbox
from ezdxf.addons import Importer
from ezdxf.math import Matrix44
from ezdxf.enums import TextEntityAlignment, MTextEntityAlignment

LAYER = "CTR_DRAWING"
REGULAR = "ARIAL_REGULAR"
BOLD = "ARIAL_BOLD"

DEFAULTS = {
    "POWER_PIN_PITCH": 0.52, "POWER_START_X": 1.55, "POWER_GROUP_GAP_PITCHES": 2.5,
    "HOOK_HEIGHT": 0.42, "TUBE_HEIGHT": 0.58, "TUBE_WIDTH": 0.09,
    "STRIP_HEIGHT": 1.6, "STRIP_HEADER_HEIGHT": 0.22, "RELAY_INNER_INSET": 0.15,
    "LABEL_TEXT_H": 0.15, "RELAY_TEXT_H": 0.14, "TAG_TEXT_H": 0.11, "PIN_NUM_TEXT_H": 0.11, "TAG_ANGLE": 70.0,
}


# ----------------------------------------------------------------- helpers
def _s(val) -> str:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return ""
    t = str(val).strip()
    return "" if t.lower() in ("", "nan", "none", "-") else t


def _num(val, name, default=None):
    t = _s(val)
    if t == "":
        if default is None:
            raise ValueError(f"{name} is required but empty.")
        return default
    try:
        return float(t)
    except ValueError:
        raise ValueError(f"{name} must be a number (got '{t}').")


def _yes(val) -> bool:
    return _s(val).upper() in ("YES", "Y", "TRUE", "1")


def _read_sheet(excel_path, sheet, anchor, required=True):
    try:
        raw = pd.read_excel(excel_path, sheet_name=sheet, header=None, dtype=object)
    except ValueError:
        if required:
            raise ValueError(f"Worksheet '{sheet}' was not found in the Excel file.")
        return pd.DataFrame()
    for idx, row in raw.iterrows():
        vals = [str(v).strip() for v in row.values]
        if anchor in vals:
            df = raw.iloc[idx + 1:].copy()
            df.columns = vals
            df = df.reset_index(drop=True)
            return df[df[anchor].notna() & (df[anchor].astype(str).str.strip() != "")]
    if required:
        raise ValueError(f"Could not find the '{anchor}' header in worksheet '{sheet}'.")
    return pd.DataFrame()


def _ml(text: str) -> str:
    """Excel text -> MTEXT. '|' or a line break starts a new line."""
    t = _s(text).replace("\r", "").replace("\n", "|")
    t = t.replace("\\", "/").replace("{", "(").replace("}", ")")
    return "\\P".join(p.strip() for p in t.split("|"))


def _fit_line(line: str, text_h: float, max_w: float) -> str:
    est = len(line) * text_h * 0.60
    if est <= max_w or not line:
        return line
    wf = max(0.55, round(max_w / est, 2))
    return "{\\W%s;%s}" % (wf, line)


# ---------------------------------------------------------------- recorder
class Recorder:
    """Collects primitives in cell units and tracks their bounding box."""

    def __init__(self):
        self.ops = []
        self.x0 = self.y0 = 1e9
        self.x1 = self.y1 = -1e9

    def _ext(self, x, y):
        self.x0, self.x1 = min(self.x0, x), max(self.x1, x)
        self.y0, self.y1 = min(self.y0, y), max(self.y1, y)

    def line(self, a, b):
        self.ops.append(("line", a, b)); self._ext(*a); self._ext(*b)

    def poly(self, pts, closed=False):
        self.ops.append(("poly", list(pts), closed))
        for p in pts:
            self._ext(*p)

    def rect(self, x0, y0, x1, y1):
        self.poly([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], True)

    def dot(self, c, r):
        self.ops.append(("dot", c, r)); self._ext(c[0] - r, c[1] - r); self._ext(c[0] + r, c[1] + r)

    def ring(self, c, r):
        self.ops.append(("ring", c, r)); self._ext(c[0] - r, c[1] - r); self._ext(c[0] + r, c[1] + r)

    def ellipse(self, c, rx, ry):
        self.ops.append(("ell", c, rx, ry)); self._ext(c[0] - rx, c[1] - ry); self._ext(c[0] + rx, c[1] + ry)

    def text(self, s, pos, h, align="MIDDLE_CENTER", rot=0.0, bold=False):
        self.ops.append(("text", s, pos, h, align, rot, bold))
        w = len(s) * h * 0.62
        a = math.radians(rot)
        dx, dy = math.cos(a), math.sin(a)
        start = {"MIDDLE_LEFT": 0.0}.get(align, -w / 2)
        end = start + w
        for t in (start, end):
            self._ext(pos[0] + dx * t - h, pos[1] + dy * t - h)
            self._ext(pos[0] + dx * t + h, pos[1] + dy * t + h)

    def mtext(self, s, pos, h, attach="MIDDLE_CENTER", bold=False, spacing=1.35):
        self.ops.append(("mtext", s, pos, h, attach, bold, spacing))
        lines = s.split("\\P")
        w = max(len(l) for l in lines) * h * 0.62
        n = len(lines)
        tot = n * h * spacing
        if attach.startswith("TOP"):
            self._ext(pos[0] - w / 2, pos[1] - tot); self._ext(pos[0] + w / 2, pos[1])
        elif attach.startswith("BOTTOM"):
            self._ext(pos[0] - w / 2, pos[1]); self._ext(pos[0] + w / 2, pos[1] + tot)
        else:
            self._ext(pos[0] - w / 2, pos[1] - tot / 2); self._ext(pos[0] + w / 2, pos[1] + tot / 2)


def _bezier(p0, p1, p2, p3, n=18):
    pts = []
    for i in range(n + 1):
        t = i / n
        a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t ** 2 * (1 - t), t ** 3
        pts.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0],
                    a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return pts


# ------------------------------------------------------------ symbol parts
def draw_hook(rec, x, y_bot, h, dot_r):
    """B24V S-type terminal: filled dot at both ends joined by an S-curve."""
    y_top = y_bot + h
    y_mid = (y_top + y_bot) / 2.0
    w = 0.11
    rec.poly(_bezier((x, y_top), (x + w, y_top - 0.02), (x + w, y_mid + 0.02), (x, y_mid))
             + _bezier((x, y_mid), (x - w, y_mid - 0.02), (x - w, y_bot + 0.02), (x, y_bot))[1:])
    rec.dot((x, y_top), dot_r)
    rec.dot((x, y_bot), dot_r)


TUBE_STEM = 0.07


def draw_tube(rec, x, y_bot, h, w, dot_r):
    """N24V tube terminal: narrow tube, flattened filled cap at each end, short stems."""
    rx, ry = w * 0.62, w * 0.40
    rec.rect(x - w / 2, y_bot, x + w / 2, y_bot + h)
    rec.line((x, y_bot + h - ry * 0.6), (x, y_bot + h + TUBE_STEM))
    rec.line((x, y_bot + ry * 0.6), (x, y_bot - TUBE_STEM))
    rec.ellipse((x, y_bot + h - ry * 0.6), rx, ry)
    rec.ellipse((x, y_bot + ry * 0.6), rx, ry)


def draw_bus(rec, x1, x2, y_end, y_bus, up):
    """Bracket-shaped bus bar joining the first and last terminal."""
    rec.poly([(x1, y_end), (x1, y_bus), (x2, y_bus), (x2, y_end)])


# --------------------------------------------------------------- the design
def build_circuit(excel_path, cfg_override=None):
    cfg = dict(DEFAULTS)

    st = _read_sheet(excel_path, "Circuit_Settings", "Parameter", required=False)
    if not st.empty:
        for _, r in st.iterrows():
            k = _s(r.get("Parameter")).upper()
            if k in cfg and _s(r.get("Value")) != "":
                cfg[k] = _num(r.get("Value"), k)
    if cfg_override:
        cfg.update(cfg_override)

    title = ""
    hd = _read_sheet(excel_path, "Rack_Header", "Parameter", required=False)
    if not hd.empty:
        for _, r in hd.iterrows():
            if _s(r.get("Parameter")).lower() == "rack_title":
                title = _s(r.get("Value"))

    groups = _read_sheet(excel_path, "Power_Groups", "Group_ID", required=False)
    relays = _read_sheet(excel_path, "Relay_Strip", "Relay_No", required=False)
    blocks = _read_sheet(excel_path, "Rack_Blocks", "Block_ID", required=False)
    if groups.empty and relays.empty and blocks.empty:
        raise ValueError("The workbook has no circuit data (Power_Groups, Relay_Strip and Rack_Blocks are all empty).")

    if not relays.empty:
        relay_ids = relays["Relay_No"].astype(str).str.strip()
        duplicate_relays = relay_ids[relay_ids.duplicated(keep=False)]
        if not duplicate_relays.empty:
            raise ValueError("Relay_Strip contains duplicate Relay_No value(s): " +
                             ", ".join(duplicate_relays.unique().tolist()))

    # Blocks are positioned by explicit X/Y/width/height values. Detect
    # accidental block-to-block collisions before emitting a crowded drawing.
    block_boxes = []
    if not blocks.empty:
        for _, block in blocks.iterrows():
            bid = _s(block.get("Block_ID")) or "(unnamed)"
            bx = _num(block.get("X_Start_Cell"), f"Rack_Blocks {bid}: X_Start_Cell")
            bw = _num(block.get("Width_Cells"), f"Rack_Blocks {bid}: Width_Cells")
            by = _num(block.get("Y_Offset_Cells"), f"Rack_Blocks {bid}: Y_Offset_Cells")
            bh = _num(block.get("Height_Cells"), f"Rack_Blocks {bid}: Height_Cells")
            if bw <= 0 or bh <= 0 or by < 0:
                raise ValueError(f"Rack_Blocks {bid}: Width_Cells and Height_Cells must be positive; Y_Offset_Cells cannot be negative.")
            # Store extents in coordinates relative to the relay-strip bottom.
            box = (bx, bx + bw, by, by + bh, bid)
            for ox0, ox1, oy0, oy1, oid in block_boxes:
                overlap_x = min(box[1], ox1) - max(box[0], ox0)
                overlap_y = min(box[3], oy1) - max(box[2], oy0)
                if overlap_x > 1e-6 and overlap_y > 1e-6:
                    raise ValueError(f"Rack_Blocks {bid} overlaps {oid}. Adjust X_Start_Cell, Y_Offset_Cells, Width_Cells or Height_Cells.")
            block_boxes.append(box)

    rec = Recorder()
    pitch = cfg["POWER_PIN_PITCH"]
    lab_h, pin_h, tag_h = cfg["LABEL_TEXT_H"], cfg["PIN_NUM_TEXT_H"], cfg["TAG_TEXT_H"]
    dot_r = 0.03
    hook_h, tube_h, tube_w = cfg["HOOK_HEIGHT"], cfg["TUBE_HEIGHT"], cfg["TUBE_WIDTH"]

    n_relays = len(relays)
    strip_h, hdr_h = cfg["STRIP_HEIGHT"], cfg["STRIP_HEADER_HEIGHT"]
    strip_bottom = -strip_h

    # ---- power groups (strip top is y = 0) ----
    y_n_label, y_n_bus, y_tube_bot = 0.18, 0.30, 0.44
    y_tube_top = y_tube_bot + tube_h
    y_b_label, y_b_bus = y_tube_top + 0.42, y_tube_top + 0.58
    y_hook_bot = y_b_bus + 0.14
    # when there is no N row the B group drops down to the strip
    summary = {"groups": 0, "relays": n_relays, "blocks": 0}

    cursor = cfg["POWER_START_X"]
    for gi, (_, g) in enumerate(groups.iterrows()):
        gid = _s(g.get("Group_ID"))
        n = int(_num(g.get("Pin_Count"), f"Power_Groups {gid}: Pin_Count"))
        if n < 1 or n > 60:
            raise ValueError(f"Power_Groups {gid}: Pin_Count must be 1 to 60.")
        gap = _num(g.get("Gap_Before_Pitches"), "Gap_Before_Pitches", cfg["POWER_GROUP_GAP_PITCHES"])
        if gi > 0:
            cursor += gap * pitch
        x_first = cursor
        xs = [x_first + i * pitch for i in range(n)]
        cursor = xs[-1]
        draw_n = _yes(g.get("Draw_N_Row")) if _s(g.get("Draw_N_Row")) else True
        shift = 0.0 if draw_n else -(y_tube_top - y_tube_bot) - 0.44   # close the gap when no N row

        # B hooks: rotated number left of the hook, small label right of it, big tag..
        def _split(col):
            raw = _s(g.get(col))
            return [t.strip() for t in raw.split(",")] if raw else []
        tags, labels = _split("Pin_Tags"), _split("Pin_Labels")
        for nm, lst in (("Pin_Tags", tags), ("Pin_Labels", labels)):
            if len(lst) > n:
                raise ValueError(f"Power_Groups {gid}: {len(lst)} {nm} given but Pin_Count is {n}.")
        small_h = tag_h * 0.85
        max_lbl = max([len(t) for t in labels] + [0]) * small_h * 0.62
        for i, x in enumerate(xs):
            yb = y_hook_bot + shift
            draw_hook(rec, x, yb, hook_h, dot_r)
            rec.text(f"{i + 1:02d}", (x - 0.13, yb + 0.17), pin_h, "MIDDLE_CENTER", rot=90.0)
            if i < len(labels) and labels[i]:
                rec.text(labels[i], (x + 0.12, yb + 0.06), small_h, "MIDDLE_LEFT", rot=90.0)
            if i < len(tags) and tags[i]:
                rec.text(tags[i], (x, yb + hook_h + 0.10 + max(0.0, max_lbl - hook_h + 0.06)), tag_h, "MIDDLE_LEFT", rot=cfg["TAG_ANGLE"])
        if _yes(g.get("B_Bus_Line")) and n > 1:
            # terminal line: every hook is attached to it by a stem
            rec.line((xs[0], y_b_bus + shift), (xs[-1], y_b_bus + shift))
            for x in xs:
                rec.line((x, y_hook_bot + shift), (x, y_b_bus + shift))
        b_lbl = _s(g.get("B_Label"))
        if b_lbl:
            group_label_width = max(pitch, (xs[-1] - xs[0]) + pitch) - 0.12
            fitted_b_label = _fit_line(b_lbl, lab_h, group_label_width)
            rec.mtext(fitted_b_label, ((xs[0] + xs[-1]) / 2, y_b_label + shift),
                      lab_h, "MIDDLE_CENTER", spacing=1.15)

        # N tubes
        if draw_n:
            for i, x in enumerate(xs):
                draw_tube(rec, x, y_tube_bot, tube_h, tube_w, dot_r)
                rec.text(f"{i + 1:02d}", (x, y_tube_top + TUBE_STEM + 0.05), pin_h, "MIDDLE_LEFT", rot=90.0)
            if _yes(g.get("N_Bus_Line")) and n > 1:
                draw_bus(rec, xs[0], xs[-1], y_tube_bot - TUBE_STEM, y_n_bus, up=True)
            n_lbl = _s(g.get("N_Label"))
            if n_lbl:
                group_label_width = max(pitch, (xs[-1] - xs[0]) + pitch) - 0.12
                fitted_n_label = _fit_line(n_lbl, lab_h, group_label_width)
                rec.mtext(fitted_n_label, ((xs[0] + xs[-1]) / 2, y_n_label),
                          lab_h, "MIDDLE_CENTER", spacing=1.15)
        summary["groups"] += 1

    # ---- relay strip  ----
    if n_relays:
        x_end = float(n_relays)
        rec.rect(0.0, strip_bottom, x_end, 0.0)
        rec.line((0.0, -hdr_h), (x_end, -hdr_h))
        for i in range(1, n_relays):
            rec.line((float(i), 0.0), (float(i), strip_bottom))
        inset = cfg["RELAY_INNER_INSET"]
        rt_h = cfg["RELAY_TEXT_H"]
        for i, (_, r) in enumerate(relays.iterrows()):
            no = _s(r.get("Relay_No"))
            try:
                no = str(int(float(no)))
            except ValueError:
                pass
            rec.text(no, (i + 0.5, -hdr_h / 2), pin_h, "MIDDLE_CENTER")
            lines = [_s(r.get(f"Line_{k}")) for k in range(1, 5)]
            lines = [l for l in lines if l]
            spare = _yes(r.get("Is_Spare"))
            if spare:
                lines = lines[:1] or ["SPARE"]
            else:
                rec.poly([(i + inset, strip_bottom), (i + inset, -hdr_h - 0.10),
                          (i + 1 - inset, -hdr_h - 0.10), (i + 1 - inset, strip_bottom)])
            if lines:
                max_w = 1.0 - (0.18 if spare else 2 * inset + 0.06)
                body = "\\P".join(_fit_line(_ml(l), rt_h, max_w) for l in lines)
                rec.mtext(body, (i + 0.5, (-hdr_h + strip_bottom) / 2 - (0.05 if not spare else 0)), rt_h, "MIDDLE_CENTER")

    # ---- blocks below the strip ----
    for _, b in blocks.iterrows():
        bid = _s(b.get("Block_ID"))
        btype = _s(b.get("Block_Type")).upper()
        if btype not in ("BOX", "POWER_PAIR", "SWITCH_3POS"):
            raise ValueError(f"Rack_Blocks {bid}: Block_Type must be BOX, POWER_PAIR or SWITCH_3POS (got '{btype}').")
        x = _num(b.get("X_Start_Cell"), f"Rack_Blocks {bid}: X_Start_Cell")
        w = _num(b.get("Width_Cells"), f"Rack_Blocks {bid}: Width_Cells")
        yo = _num(b.get("Y_Offset_Cells"), f"Rack_Blocks {bid}: Y_Offset_Cells")
        h = _num(b.get("Height_Cells"), f"Rack_Blocks {bid}: Height_Cells")
        if w <= 0 or h <= 0:
            raise ValueError(f"Rack_Blocks {bid}: width and height must be greater than zero.")
        top = strip_bottom - yo
        bot = top - h
        inside, above, below = _ml(b.get("Text_Inside")), _ml(b.get("Caption_Above")), _ml(b.get("Caption_Below"))
        bold = _yes(b.get("Bold_Caption"))

        if btype in ("BOX", "SWITCH_3POS"):
            rec.rect(x, bot, x + w, top)
            if btype == "SWITCH_3POS":
                cx = x + w / 2
                rec.line((cx, top), (cx, top - 0.42 * h))
                rec.dot((cx - 0.12, top - 0.62 * h), 0.02)
                rec.dot((cx + 0.12, top - 0.62 * h), 0.02)
            if inside:
                lines = inside.split("\\P")
                body = "\\P".join(_fit_line(l, lab_h, w - 0.1) for l in lines)
                rec.mtext(body, (x + w / 2, (top + bot) / 2), lab_h, "MIDDLE_CENTER")
            cap_x = x + w / 2
            if above:
                rec.mtext(above, (cap_x, top + 0.07), lab_h, "BOTTOM_CENTER", bold)
            if below:
                rec.mtext(below, (cap_x, bot - 0.07), lab_h, "TOP_CENTER", bold)
        else:  # POWER_PAIR: B24V hook + N24V tube side by side
            xb, xn = x, x + w
            draw_hook(rec, xb, bot + 0.12, h - 0.12, dot_r)
            draw_tube(rec, xn, bot + 0.12, h - 0.12, tube_w, dot_r)
            rec.text("B24V", (xb, bot - 0.03), lab_h, "MIDDLE_CENTER", bold=True)
            rec.text("N24V", (xn, bot - 0.03), lab_h, "MIDDLE_CENTER", bold=True)
            if below:
                rec.mtext(below, ((xb + xn) / 2, bot - 0.16), lab_h, "TOP_CENTER", bold)
            if above:
                rec.mtext(above, ((xb + xn) / 2, top + 0.07), lab_h, "BOTTOM_CENTER", bold)
        summary["blocks"] += 1

    if not rec.ops:
        raise ValueError("Nothing to draw: the circuit sheets contain no usable rows.")
    return rec, title, summary


# ------------------------------------------------------------------ output
def _emit(rec, msp, sx, tx, ty):
    """Write recorded primitives to modelspace. X = tx + x*sx, Y = ty + y*sx."""
    def P(p):
        return (tx + p[0] * sx, ty + p[1] * sx)

    attr = {"layer": LAYER}
    for op in rec.ops:
        k = op[0]
        if k == "line":
            msp.add_line(P(op[1]), P(op[2]), dxfattribs=attr)
        elif k == "poly":
            msp.add_lwpolyline([P(p) for p in op[1]], close=op[2], dxfattribs=attr)
        elif k == "ell":
            c, rx, ry = P(op[1]), op[2] * sx, op[3] * sx
            msp.add_ellipse(c, major_axis=(rx, 0, 0), ratio=ry / rx, dxfattribs=attr)
            hatch = msp.add_hatch(dxfattribs=attr)
            hatch.paths.add_edge_path().add_ellipse(center=c, major_axis=(rx, 0), ratio=ry / rx,
                                                    start_angle=0.0, end_angle=360.0)
        elif k == "ring":
            msp.add_circle(P(op[1]), radius=op[2] * sx, dxfattribs=attr)
        elif k == "dot":
            c, r = P(op[1]), op[2] * sx
            msp.add_circle(c, radius=r, dxfattribs=attr)
            hatch = msp.add_hatch(dxfattribs=attr)
            hatch.paths.add_edge_path().add_arc(center=c, radius=r, start_angle=0, end_angle=360)
        elif k == "text":
            _, s, pos, h, align, rot, bold = op
            msp.add_text(s, dxfattribs={"height": h * sx, "rotation": rot, "layer": LAYER,
                                        "style": BOLD if bold else REGULAR}
                         ).set_placement(P(pos), align=getattr(TextEntityAlignment, align))
        elif k == "mtext":
            _, s, pos, h, attach, bold, spacing = op
            m = msp.add_mtext(s, dxfattribs={"char_height": h * sx, "layer": LAYER,
                                             "style": BOLD if bold else REGULAR,
                                             "line_spacing_factor": spacing})
            m.set_location(insert=P(pos), attachment_point=getattr(MTextEntityAlignment, attach))


def generate_circuit_layout(excel_path, template_dxf_path, output_dxf_path,
                            detect_template_frame, update_sheet_number_texts,
                            rack_title=""):
    rec, sheet_title, summary = build_circuit(excel_path)
    header_title = rack_title.strip() or sheet_title or "RELAY RACK"

    tpl_doc = ezdxf.readfile(template_dxf_path)
    tpl_msp = tpl_doc.modelspace()
    fx0, fy0, fx1, fy1 = detect_template_frame(tpl_msp)
    raw_w, raw_h = fx1 - fx0, fy1 - fy0
    if raw_w <= 0 or raw_h <= 0:
        raise ValueError("Could not detect valid frame dimensions in template DXF.")

    out = ezdxf.new(tpl_doc.dxfversion, setup=True)
    out.units = units.MM
    msp = out.modelspace()
    if REGULAR not in out.styles:
        out.styles.add(REGULAR, font="arial.ttf")
    if BOLD not in out.styles:
        out.styles.add(BOLD, font="arialbd.ttf")
    if LAYER not in out.layers:
        out.layers.add(LAYER, color=7)

    # same landscape drawing area rules as the CTR sheets
    sheet_w, sheet_h = raw_w, raw_h
    margin_x = sheet_w * 0.045
    x_min = margin_x + sheet_w * 0.02
    x_max = sheet_w - margin_x - sheet_w * 0.01
    y_min = sheet_h * 0.127 + sheet_h * 0.03
    y_max = sheet_h * 0.885
    title_y = sheet_h * 0.950

    bw, bh = rec.x1 - rec.x0, rec.y1 - rec.y0
    avail_w, avail_h = x_max - x_min, y_max - y_min
    sx = min(avail_w / bw, avail_h / bh)

    base = max(10.0, min(sheet_w, sheet_h) * 0.04)
    ox, oy = base, base

    importer = Importer(tpl_doc, out)
    imported = []
    for ent in tpl_msp:
        try:
            e = bbox.extents([ent])
            if e.has_data and (e.extmax.x < fx0 - 2 or e.extmin.x > fx1 + 2 or e.extmax.y < fy0 - 2 or e.extmin.y > fy1 + 2):
                continue
        except Exception:
            pass
        importer.import_entity(ent, msp)
        imported.append(msp[-1])
    importer.finalize()
    m = Matrix44.translate(ox - fx0, oy - fy0, 0.0)
    for ent in imported:
        try:
            ent.transform(m)
        except Exception:
            pass
        if hasattr(ent.dxf, "color"):
            ent.dxf.color = 7
    update_sheet_number_texts(imported, 1, 1)

    title_h = max(3.6, avail_w * 0.015)
    msp.add_text(header_title, dxfattribs={"height": title_h, "style": REGULAR, "layer": LAYER}
                 ).set_placement((ox + (x_min + x_max) / 2, oy + title_y), align=TextEntityAlignment.MIDDLE_CENTER)

    # centre the drawing in the free area
    tx = ox + x_min + (avail_w - bw * sx) / 2 - rec.x0 * sx
    ty = oy + y_min + (avail_h - bh * sx) / 2 - rec.y0 * sx
    _emit(rec, msp, sx, tx, ty)

    out.saveas(output_dxf_path)
    summary["scale_mm_per_cell"] = round(sx, 2)
    return summary
