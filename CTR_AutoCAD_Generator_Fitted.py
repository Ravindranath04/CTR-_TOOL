import itertools
import math
import os
import re
import uuid
from pathlib import Path
from flask import Flask, request, render_template_string, send_file, flash, redirect, url_for
from werkzeug.utils import secure_filename
import pandas as pd
import ezdxf
from ezdxf import units, bbox
from ezdxf.addons import Importer
from ezdxf.math import Matrix44
from ezdxf.enums import TextEntityAlignment, MTextEntityAlignment
from ctr_circuit_layout import generate_circuit_layout


def clean_str(val) -> str:
    if pd.isna(val) or str(val).strip().lower() in ("", "nan", "none", "-"):
        return ""
    return str(val).strip()


def load_sheet_with_header(excel_path: str, sheet_name: str, anchor_col: str) -> pd.DataFrame:
    raw = pd.read_excel(excel_path, sheet_name=sheet_name, header=None)
    header_idx = None
    for idx, row in raw.iterrows():
        vals = [str(v).strip() for v in row.values]
        if anchor_col in vals:
            header_idx = idx
            break
    if header_idx is None:
        return pd.DataFrame()
    df = raw.iloc[header_idx + 1 :].copy()
    df.columns = [str(v).strip() for v in raw.iloc[header_idx].values]
    return df.reset_index(drop=True)


def group_consecutive_pins(records, field_name):
    """Group equal non-empty values only across physically consecutive pins."""
    spans = []
    current_items = []
    current_label = ""
    previous_pin = None

    def flush():
        if current_items and current_label:
            spans.append({
                "start_pin": int(float(current_items[0]["Pin_No"])),
                "end_pin": int(float(current_items[-1]["Pin_No"])),
                "label": current_label,
                "items": list(current_items),
            })

    for rec in records:
        label = clean_str(rec.get(field_name))
        pin = int(float(rec["Pin_No"]))
        if not label:
            flush()
            current_items = []
            current_label = ""
            previous_pin = pin
            continue

        # Normalize case and repeated whitespace for comparison, but retain
        # the first row's original spelling for the displayed label.
        normalized = " ".join(label.split()).casefold()
        previous_normalized = " ".join(current_label.split()).casefold()
        if current_items and (pin != previous_pin + 1 or normalized != previous_normalized):
            flush()
            current_items = []
            current_label = ""

        if not current_items:
            current_label = label
        current_items.append(rec)
        previous_pin = pin

    flush()
    return spans


def group_signal_label_spans(records):
    """Group repeated signal labels over adjacent pins with matching orientation.

    Label comparison ignores case and repeated whitespace. Orientation remains
    part of the key so a horizontal label is never merged with a vertical one.
    """
    spans = []
    current_items = []
    current_label = ""
    current_orientation = "HORIZONTAL"
    previous_pin = None

    def flush():
        if current_items and current_label:
            spans.append({
                "start_pin": int(float(current_items[0]["Pin_No"])),
                "end_pin": int(float(current_items[-1]["Pin_No"])),
                "label": current_label,
                "orientation": current_orientation,
                "items": list(current_items),
            })

    for rec in records:
        label = clean_str(rec.get("_signal_label"))
        orientation = clean_str(rec.get("_signal_orientation")).upper() or "HORIZONTAL"
        orientation = "VERTICAL" if orientation in ("VERTICAL", "V") else "HORIZONTAL"
        pin = int(float(rec["Pin_No"]))
        normalized = " ".join(label.split()).casefold()
        current_normalized = " ".join(current_label.split()).casefold()

        if not label:
            flush()
            current_items = []
            current_label = ""
            previous_pin = pin
            continue

        if current_items and (
            pin != previous_pin + 1
            or normalized != current_normalized
            or orientation != current_orientation
        ):
            flush()
            current_items = []
            current_label = ""

        if not current_items:
            current_label = label
            current_orientation = orientation
        current_items.append(rec)
        previous_pin = pin

    flush()
    return spans


def get_first_value(record, *field_names):
    """Return the first populated value from compatible Excel column names."""
    for field_name in field_names:
        value = clean_str(record.get(field_name))
        if value:
            return value
    return ""


def detect_template_frame(tpl_msp):
    """Detect the real outer rectangular border, including borders nested in an INSERT.

    Some title-block DXFs contain MTEXT whose calculated width extends beyond
    the visible border. Using the INSERT bounding box therefore gives a false
    frame width. This function first expands INSERTs and detects the longest
    horizontal and vertical border lines.
    """
    entities = []
    for ent in tpl_msp:
        entities.append(ent)
        if ent.dxftype() == "INSERT":
            try:
                entities.extend(list(ent.virtual_entities()))
            except Exception:
                pass

    # Prefer the largest closed polyline, if the template has one.
    best_rect = None
    best_area = 0.0
    for ent in entities:
        if ent.dxftype() in ("LWPOLYLINE", "POLYLINE"):
            try:
                ext = bbox.extents([ent])
                if ext.has_data and getattr(ent, "closed", False):
                    area = ext.size.x * ext.size.y
                    if area > best_area:
                        best_area = area
                        best_rect = (ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y)
            except Exception:
                pass
    if best_rect is not None and best_area > 1000.0:
        return best_rect

    # The supplied template uses four long LINE entities for its outer frame.
    horizontal = []
    vertical = []
    for ent in entities:
        if ent.dxftype() != "LINE":
            continue
        try:
            a, b = ent.dxf.start, ent.dxf.end
            dx, dy = abs(b.x - a.x), abs(b.y - a.y)
            if dy <= 0.05 and dx > 100.0:
                horizontal.append((dx, min(a.x, b.x), max(a.x, b.x), (a.y + b.y) / 2.0))
            elif dx <= 0.05 and dy > 100.0:
                vertical.append((dy, min(a.y, b.y), max(a.y, b.y), (a.x + b.x) / 2.0))
        except Exception:
            pass

    if horizontal and vertical:
        # Longest horizontal/vertical frame edges establish the real border.
        longest_h = max(v[0] for v in horizontal)
        longest_v = max(v[0] for v in vertical)
        h_edges = [v for v in horizontal if v[0] >= longest_h * 0.98]
        v_edges = [v for v in vertical if v[0] >= longest_v * 0.98]
        min_x = min(v[1] for v in h_edges)
        max_x = max(v[2] for v in h_edges)
        min_y = min(v[1] for v in v_edges)
        max_y = max(v[2] for v in v_edges)
        if max_x > min_x and max_y > min_y:
            return min_x, min_y, max_x, max_y

    # Fallback to the combined extents when no rectangular border is detectable.
    full = bbox.extents(entities)
    if full.has_data:
        return full.extmin.x, full.extmin.y, full.extmax.x, full.extmax.y
    raise ValueError("Could not detect the template frame. Please check the DXF file.")


def fit_label_to_slot(label: str, slot_width: float, text_h: float) -> str:
    """Wrap cable text to its own pin-span instead of allowing it to run into neighbours."""
    label = clean_str(label)
    if not label:
        return ""

    approx_char_w = text_h * 0.56
    avail = max(slot_width - 1.0, text_h * 1.8)
    max_chars = max(2, int(avail / max(approx_char_w, 0.1)))

    words = label.split()
    lines = []
    current = ""
    for word in words:
        # Break unusually long tokens as well; these occur in cable IDs.
        chunks = [word[i:i + max_chars] for i in range(0, len(word), max_chars)] if len(word) > max_chars else [word]
        for chunk in chunks:
            candidate = f"{current} {chunk}".strip()
            if current and len(candidate) > max_chars:
                lines.append(current)
                current = chunk
            else:
                current = candidate
    if current:
        lines.append(current)

    # Keep a little visual breathing room and use a width factor only when a
    # single indivisible token is wider than its allotted pin span.
    return "\\P".join(lines)


def draw_signal_label_horizontal(msp, label, x_center, y_top, slot_width,
                                 text_h, style, layer, attachment):
    """Draw a horizontally oriented signal label constrained to its pin span."""
    fitted = fit_label_to_slot(label, slot_width, text_h)
    if not fitted:
        return 0
    line_count = fitted.count("\\P") + 1
    usable_width = max(slot_width * 0.92, text_h * 1.8)
    mtext = msp.add_mtext(
        fitted,
        dxfattribs={
            "char_height": text_h,
            "width": usable_width,
            "style": style,
            "layer": layer,
            "line_spacing_factor": 1.12,
        },
    )
    mtext.set_location(insert=(x_center, y_top), attachment_point=attachment)
    return line_count


def draw_solid_dot(msp, center, radius, layer="CTR_DRAWING"):
    msp.add_circle(center, radius=radius, dxfattribs={"layer": layer})
    hatch = msp.add_hatch(dxfattribs={"layer": layer})
    edge_path = hatch.paths.add_edge_path()
    edge_path.add_arc(center=center, radius=radius, start_angle=0, end_angle=360)


def draw_solid_ellipse(msp, center, rx, ry, layer="CTR_DRAWING"):
    """Filled ellipse used for the flattened end caps of a tube terminal."""
    ratio = ry / rx
    msp.add_ellipse(center, major_axis=(rx, 0, 0), ratio=ratio, dxfattribs={"layer": layer})
    hatch = msp.add_hatch(dxfattribs={"layer": layer})
    hatch.paths.add_edge_path().add_ellipse(center, major_axis=(rx, 0), ratio=ratio, start_angle=0.0, end_angle=360.0)


def draw_tube_terminal(msp, x, y_top, y_bot, tube_w, stem, layer):
    """Reference terminal: narrow tube, flattened filled cap at each end, short stem beyond each cap."""
    msp.add_lwpolyline(
        [(x - tube_w / 2, y_bot), (x + tube_w / 2, y_bot), (x + tube_w / 2, y_top), (x - tube_w / 2, y_top)],
        close=True, dxfattribs={"layer": layer},
    )
    rx, ry = tube_w * 0.62, tube_w * 0.40
    cy_top, cy_bot = y_top - ry * 0.6, y_bot + ry * 0.6
    msp.add_line((x, cy_top), (x, y_top + stem), dxfattribs={"layer": layer})
    msp.add_line((x, cy_bot), (x, y_bot - stem), dxfattribs={"layer": layer})
    draw_solid_ellipse(msp, (x, cy_top), rx, ry, layer)
    draw_solid_ellipse(msp, (x, cy_bot), rx, ry, layer)


TERMINAL_TYPES = {
    "TUBE": "Tube terminal (capsule with end caps)",
    "S_TYPE": "S-type terminal (curved hook with end dots)",
    "LINE_DOT": "Line terminal (straight line with end dots)",
}


def _bezier_pts(p0, p1, p2, p3, n=18):
    pts = []
    for i in range(n + 1):
        t = i / n
        a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t ** 2 * (1 - t), t ** 3
        pts.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return pts


def draw_s_terminal(msp, x, y_top, y_bot, tube_w, stem, layer):
    """S-type terminal: filled dot at each end joined by an S-curve, stems beyond the dots."""
    r = tube_w * 0.40
    y_mid = (y_top + y_bot) / 2.0
    w = tube_w * 1.1
    pts = _bezier_pts((x, y_top), (x + w, y_top - (y_top - y_bot) * 0.04), (x + w, y_mid + (y_top - y_bot) * 0.04), (x, y_mid))
    pts += _bezier_pts((x, y_mid), (x - w, y_mid - (y_top - y_bot) * 0.04), (x - w, y_bot + (y_top - y_bot) * 0.04), (x, y_bot))[1:]
    msp.add_lwpolyline(pts, dxfattribs={"layer": layer})
    msp.add_line((x, y_top), (x, y_top + stem), dxfattribs={"layer": layer})
    msp.add_line((x, y_bot), (x, y_bot - stem), dxfattribs={"layer": layer})
    draw_solid_dot(msp, (x, y_top), radius=r, layer=layer)
    draw_solid_dot(msp, (x, y_bot), radius=r, layer=layer)


def draw_line_terminal(msp, x, y_top, y_bot, tube_w, stem, layer):
    """Line terminal: one straight line with a filled dot at each end, stems beyond the dots."""
    r = tube_w * 0.40
    msp.add_line((x, y_top + stem), (x, y_bot - stem), dxfattribs={"layer": layer})
    draw_solid_dot(msp, (x, y_top), radius=r, layer=layer)
    draw_solid_dot(msp, (x, y_bot), radius=r, layer=layer)


def draw_terminal(msp, kind, x, y_top, y_bot, tube_w, stem, layer):
    if kind == "S_TYPE":
        draw_s_terminal(msp, x, y_top, y_bot, tube_w, stem, layer)
    elif kind == "LINE_DOT":
        draw_line_terminal(msp, x, y_top, y_bot, tube_w, stem, layer)
    else:
        draw_tube_terminal(msp, x, y_top, y_bot, tube_w, stem, layer)


def draw_bracket_top(
    msp, x1, x2, y_base, height, label, slot_width,
    style="ARIAL_REGULAR", layer="CTR_DRAWING", text_h=2.0
):
    y_top = y_base + height
    msp.add_lwpolyline(
        [(x1, y_base), (x1, y_top), (x2, y_top), (x2, y_base)],
        dxfattribs={"layer": layer},
    )
    mid_x = (x1 + x2) / 2.0
    fitted_text = fit_label_to_slot(label, slot_width, text_h)
    mtext = msp.add_mtext(
        fitted_text,
        dxfattribs={"char_height": text_h, "width": max(slot_width - 1.0, text_h * 1.8), "style": style, "layer": layer, "line_spacing_factor": 1.12},
    )
    mtext.set_location(insert=(mid_x, y_top + (text_h * 0.45)), attachment_point=MTextEntityAlignment.BOTTOM_CENTER)
    return "\\P" in fitted_text


def draw_bracket_bottom(
    msp, x1, x2, y_base, height, label, slot_width, tag_info=None,
    style="ARIAL_REGULAR", layer="CTR_DRAWING", text_h=2.0, circle_r=1.6
):
    y_bot = y_base - height

    pts = []
    if tag_info and tag_info[1] == "LEFT":
        pts.append((x1, y_bot))
    else:
        pts.extend([(x1, y_base), (x1, y_bot)])

    if tag_info and tag_info[1] == "RIGHT":
        pts.append((x2, y_bot))
    else:
        pts.extend([(x2, y_bot), (x2, y_base)])

    msp.add_lwpolyline(pts, dxfattribs={"layer": layer})

    if tag_info:
        tag_char, side = tag_info
        cx = (x1 - circle_r) if side == "LEFT" else (x2 + circle_r)
        cy = y_bot
        msp.add_circle((cx, cy), radius=circle_r, dxfattribs={"layer": layer})
        msp.add_text(
            tag_char,
            dxfattribs={"height": text_h * 0.88, "style": style, "layer": layer},
        ).set_placement((cx, cy), align=TextEntityAlignment.MIDDLE_CENTER)

    mid_x = (x1 + x2) / 2.0
    fitted_text = fit_label_to_slot(label, slot_width, text_h)
    mtext = msp.add_mtext(
        fitted_text,
        dxfattribs={"char_height": text_h, "width": max(slot_width - 1.0, text_h * 1.8), "style": style, "layer": layer, "line_spacing_factor": 1.12},
    )
    mtext.set_location(insert=(mid_x, y_bot - (text_h * 0.50)), attachment_point=MTextEntityAlignment.TOP_CENTER)


def draw_fitted_ctr_row(
    msp, records, row_name, header_x, first_pin_x, y_mid,
    pin_pitch, row_pitch_y, is_vertical, font_style, layer_name, terminal_type="TUBE"
):
    link_h = min(18.5, row_pitch_y * 0.31)
    dot_r = max(0.50, min(0.90, pin_pitch * 0.08))

    pin_num_h = max(1.7, min(2.75, pin_pitch * 0.235, row_pitch_y * 0.050))
    lbl_text_h = 2.2  # Fixed AutoCAD label text height requested by the user (drawing units).
    row_hdr_h = max(4.0, min(8.0, row_pitch_y * 0.155))
    circle_r = max(1.2, min(1.8, pin_pitch * 0.15))

    tube_w = max(2.1, min(4.0, pin_pitch * 0.30))
    stem = max(2.2, link_h * 0.20)          # stem beyond each tube cap
    tick_h = max(2.0, link_h * 0.16)        # bracket tick length
    # Top: bracket tick stops just short of the stem (small gap, as in the reference).
    top_brk_offset = stem + stem * 0.30
    top_brk_h = tick_h
    # Bottom: the tick continues the stem down to the cable bracket line.
    bot_brk_offset = stem
    bot_brk_h = tick_h

    y_top_dot = y_mid + (link_h / 2.0)
    y_bot_dot = y_mid - (link_h / 2.0)

    row_label = f"{row_name}"
    msp.add_text(
        row_label,
        dxfattribs={"height": row_hdr_h, "style": font_style, "layer": layer_name},
    ).set_placement((header_x, y_mid), align=TextEntityAlignment.MIDDLE_CENTER)

    for rec in records:
        pin = int(float(rec["Pin_No"]))
        x = first_pin_x + ((pin - 1) * pin_pitch)

        pin_terminal_type = clean_str(rec.get("_terminal_type")).upper() or terminal_type
        if pin_terminal_type not in TERMINAL_TYPES:
            raise ValueError(
                f"CTR row '{row_name}', pin {pin}: invalid terminal type '{pin_terminal_type}'."
            )
        draw_terminal(msp, pin_terminal_type, x, y_top_dot, y_bot_dot, tube_w, stem, layer_name)

        if pin_terminal_type == "S_TYPE":
            # S-type: number runs vertically beside the hook (as on the reference circuit)
            msp.add_text(
                f"{pin:02d}",
                dxfattribs={"height": pin_num_h, "style": font_style, "layer": layer_name, "rotation": 90.0},
            ).set_placement((x - max(tube_w * 1.5, pin_pitch * 0.28), y_mid), align=TextEntityAlignment.MIDDLE_CENTER)
        else:
            msp.add_text(
                f"{pin:02d}",
                dxfattribs={"height": pin_num_h, "style": font_style, "layer": layer_name},
            ).set_placement((x - pin_pitch * 0.45, y_mid), align=TextEntityAlignment.MIDDLE_CENTER)

        jumper_to = clean_str(rec.get("Horizontal_Jumper_To"))
        if jumper_to:
            target_pin = int(float(jumper_to))
            x_target = first_pin_x + ((target_pin - 1) * pin_pitch)
            y_j = y_top_dot - link_h * 0.12
            msp.add_line((x, y_j), (x_target, y_j), dxfattribs={"layer": layer_name})

    # ------------------------------------------------------------------
    # Signal cable labels are controlled independently on each side of
    # the terminal.  The orientation is part of the grouping key so that
    # adjacent pins with the same label but different orientations are
    # never accidentally rendered as one label.
    # Supported Excel headers:
    #   Top_Signal_Label / Top_Signal_Cable_Label
    #   Top_Text_Orientation / Top_Signal_Text_Orientation
    #   Bottom_Signal_Label / Bottom_Signal_Cable_Label
    #   Bottom_Text_Orientation / Bottom_Signal_Text_Orientation
    # ------------------------------------------------------------------
    top_records = []
    for rec in records:
        label = get_first_value(rec, "Top_Signal_Label", "Top_Signal_Cable_Label")
        orient = get_first_value(
            rec, "Top_Text_Orientation", "Top_Signal_Text_Orientation"
        ).upper()
        orient = "VERTICAL" if orient in ("VERTICAL", "V") else "HORIZONTAL"
        top_records.append({
            **rec,
            "_signal_label": label,
            "_signal_group": f"{label}\x1f{orient}" if label else "",
            "_signal_orientation": orient,
        })

    any_top_wrapped = False
    top_spans = group_signal_label_spans(top_records)
    for sp in top_spans:
        first_item = sp["items"][0]
        label = sp["label"]
        orient = sp["orientation"]
        x1 = first_pin_x + ((sp["start_pin"] - 1) * pin_pitch)
        x2 = first_pin_x + ((sp["end_pin"] - 1) * pin_pitch)
        span_count = sp["end_pin"] - sp["start_pin"] + 1
        slot_w = span_count * pin_pitch
        mid_x = (x1 + x2) / 2.0

        if orient == "VERTICAL":
            # Draw vertical label above the terminal for both single-pin
            # and multi-pin spans (the previous code handled single pins only).
            msp.add_text(
                label,
                dxfattribs={
                    "height": lbl_text_h,
                    "rotation": 90.0,
                    "style": font_style,
                    "layer": layer_name,
                },
            ).set_placement(
                (mid_x, y_top_dot + stem + 0.8),
                align=TextEntityAlignment.MIDDLE_LEFT,
            )
        else:
            pad = (pin_pitch * 0.18) if sp["start_pin"] == sp["end_pin"] else 0.0
            wrapped = draw_bracket_top(
                msp,
                x1 - pad,
                x2 + pad,
                y_base=y_top_dot + top_brk_offset,
                height=top_brk_h,
                label=label,
                slot_width=slot_w,
                style=font_style,
                layer=layer_name,
                text_h=lbl_text_h,
            )
            if wrapped:
                any_top_wrapped = True

    # Existing upper/top cable bracket logic is retained without changes.
    upper_spans = group_consecutive_pins(records, "Upper_Top_Cable_Label")
    extra_lift = (lbl_text_h * 1.35) if any_top_wrapped else 0.0
    for sp in upper_spans:
        x1 = first_pin_x + ((sp["start_pin"] - 1) * pin_pitch)
        x2 = first_pin_x + ((sp["end_pin"] - 1) * pin_pitch)
        span_count = sp["end_pin"] - sp["start_pin"] + 1
        slot_w = span_count * pin_pitch
        draw_bracket_top(
            msp,
            x1,
            x2,
            y_base=y_top_dot + top_brk_offset + top_brk_h + (lbl_text_h * 2.0) + extra_lift,
            height=top_brk_h,
            label=sp["label"],
            slot_width=slot_w,
            style=font_style,
            layer=layer_name,
            text_h=lbl_text_h,
        )

    bottom_signal_records = []
    for rec in records:
        label = get_first_value(rec, "Bottom_Signal_Label", "Bottom_Signal_Cable_Label")
        orient = get_first_value(
            rec, "Bottom_Text_Orientation", "Bottom_Signal_Text_Orientation"
        ).upper()
        orient = "VERTICAL" if orient in ("VERTICAL", "V") else "HORIZONTAL"
        bottom_signal_records.append({
            **rec,
            "_signal_label": label,
            "_signal_group": f"{label}\x1f{orient}" if label else "",
            "_signal_orientation": orient,
        })

    bottom_signal_spans = group_signal_label_spans(bottom_signal_records)
    # Keep the legacy bottom cable bracket below the signal labels. The extra
    # clearance is calculated from the tallest wrapped label in this row.
    bottom_signal_depth = 0.0
    for sp in bottom_signal_spans:
        first_item = sp["items"][0]
        label = sp["label"]
        orient = sp["orientation"]
        x1 = first_pin_x + ((sp["start_pin"] - 1) * pin_pitch)
        x2 = first_pin_x + ((sp["end_pin"] - 1) * pin_pitch)
        span_count = sp["end_pin"] - sp["start_pin"] + 1
        slot_w = span_count * pin_pitch
        mid_x = (x1 + x2) / 2.0
        text_y = y_bot_dot - stem - (lbl_text_h * 0.65)

        if orient == "VERTICAL":
            # Vertical labels stay centred on their own pin span.
            msp.add_text(
                label,
                dxfattribs={
                    "height": lbl_text_h,
                    "rotation": 90.0,
                    "style": font_style,
                    "layer": layer_name,
                },
            ).set_placement(
                (mid_x, text_y),
                align=TextEntityAlignment.MIDDLE_RIGHT,
            )
            label_depth = max(lbl_text_h * 1.8, len(label) * lbl_text_h * 0.58)
        else:
            line_count = draw_signal_label_horizontal(
                msp,
                label,
                mid_x,
                text_y,
                slot_w,
                max(1.15, lbl_text_h * 0.78),
                font_style,
                layer_name,
                MTextEntityAlignment.TOP_CENTER,
            )
            label_depth = line_count * max(1.15, lbl_text_h * 0.78) * 1.18
        # For a repeated label spanning multiple adjacent terminals, draw one
        # shared U-shaped connector below the text. This makes the pin group
        # visually explicit, matching the grouped-label treatment in the
        # supplied Terminal C reference. Single-pin labels remain uncluttered.
        if span_count > 1:
            connector_y = text_y - label_depth - (lbl_text_h * 0.28)
            connector_top_y = y_bot_dot - (stem * 0.28)
            msp.add_lwpolyline(
                [
                    (x1, connector_top_y),
                    (x1, connector_y),
                    (x2, connector_y),
                    (x2, connector_top_y),
                ],
                dxfattribs={"layer": layer_name},
            )
            label_depth += lbl_text_h * 0.28

        bottom_signal_depth = max(bottom_signal_depth, label_depth)

    # Existing bottom cable labels retain their original position and tags.
    bot_spans = group_consecutive_pins(records, "Bottom_Cable_Label")
    bottom_bracket_y_base = y_bot_dot - bot_brk_offset - (
        bottom_signal_depth + lbl_text_h * 0.85 if bottom_signal_depth else 0.0
    )
    max_bottom_cable_lines = 0
    for sp in bot_spans:
        x1 = first_pin_x + ((sp["start_pin"] - 1) * pin_pitch)
        x2 = first_pin_x + ((sp["end_pin"] - 1) * pin_pitch)
        span_count = sp["end_pin"] - sp["start_pin"] + 1
        slot_w = span_count * pin_pitch

        tag_info = None
        start_tag = clean_str(sp["items"][0].get("Bottom_Circle_Tag"))
        end_tag = clean_str(sp["items"][-1].get("Bottom_Circle_Tag"))
        if start_tag:
            tag_info = (start_tag.strip("()"), "LEFT")
        elif end_tag:
            tag_info = (end_tag.strip("()"), "RIGHT")

        fitted_bottom_label = fit_label_to_slot(sp["label"], slot_w, lbl_text_h)
        max_bottom_cable_lines = max(
            max_bottom_cable_lines, fitted_bottom_label.count("\\P") + 1
        )
        pad = (pin_pitch * 0.18) if sp["start_pin"] == sp["end_pin"] else 0.0
        draw_bracket_bottom(
            msp,
            x1 - pad,
            x2 + pad,
            y_base=bottom_bracket_y_base,
            height=bot_brk_h,
            label=sp["label"],
            slot_width=slot_w,
            tag_info=tag_info,
            style=font_style,
            layer=layer_name,
            text_h=lbl_text_h,
            circle_r=circle_r,
        )

    # NEW: Lower_Bottom_Cable_Label is an additional, independent cable-label
    # tier. It is drawn below Bottom_Cable_Label and does not replace or alter
    # the existing bottom signal labels, cable labels, or circle-tag behaviour.
    lower_bottom_records = []
    for rec in records:
        lower_label = get_first_value(
            rec, "Lower_Bottom_Cable_Label", "lower_bottom_cable_label"
        )
        lower_bottom_records.append({**rec, "_lower_bottom_label": lower_label})

    lower_bottom_spans = group_consecutive_pins(
        lower_bottom_records, "_lower_bottom_label"
    )
    if lower_bottom_spans:
        # The previous bottom cable label is MTEXT anchored below its bracket.
        # Reserve enough room for its wrapped lines before drawing the new tier.
        previous_text_depth = (
            max_bottom_cable_lines * lbl_text_h * 1.12 if bot_spans else 0.0
        )
        lower_bottom_y_base = (
            bottom_bracket_y_base
            - bot_brk_h
            - (lbl_text_h * 0.50 if bot_spans else 0.0)
            - previous_text_depth
            - max(1.5, lbl_text_h * 0.65)
        )
        for sp in lower_bottom_spans:
            x1 = first_pin_x + ((sp["start_pin"] - 1) * pin_pitch)
            x2 = first_pin_x + ((sp["end_pin"] - 1) * pin_pitch)
            span_count = sp["end_pin"] - sp["start_pin"] + 1
            slot_w = span_count * pin_pitch
            pad = (pin_pitch * 0.18) if sp["start_pin"] == sp["end_pin"] else 0.0
            draw_bracket_bottom(
                msp,
                x1 - pad,
                x2 + pad,
                y_base=lower_bottom_y_base,
                height=bot_brk_h,
                label=sp["label"],
                slot_width=slot_w,
                tag_info=None,
                style=font_style,
                layer=layer_name,
                text_h=lbl_text_h,
                circle_r=circle_r,
            )


def update_sheet_number_texts(entities, sheet_num: int, total_sheets: int):
    sheet_str = f"{sheet_num:02d}/{total_sheets:02d}"
    for ent in entities:
        dxftype = ent.dxftype()
        if dxftype == "TEXT":
            txt_u = ent.dxf.text.upper()
            if "SHEET NO" in txt_u:
                ent.dxf.text = f"SHEET NO.{sheet_str}"
            elif "/" in txt_u and len(txt_u.strip()) <= 7 and all(c.isdigit() or c in "/ " for c in txt_u.strip()):
                ent.dxf.text = sheet_str
        elif dxftype == "MTEXT":
            if "SHEET NO" in ent.text.upper():
                ent.text = f"SHEET NO.{sheet_str}"
        elif dxftype == "INSERT":
            for attrib in ent.attribs:
                if "SHEET" in attrib.dxf.tag.upper() or "SHEET NO" in attrib.dxf.text.upper():
                    attrib.dxf.text = f"SHEET NO.{sheet_str}"



def parse_terminal_override_rules(raw_rules):
    """Parse UI rules such as A:1-5=S_TYPE; B:8=LINE_DOT."""
    overrides = {}
    raw_rules = (raw_rules or "").strip()
    if not raw_rules:
        return overrides
    for token in re.split(r"[;\n]+", raw_rules):
        token = token.strip()
        if not token:
            continue
        match = re.fullmatch(
            r"\s*([A-Za-z0-9_-]+)\s*:\s*(\d+)\s*(?:-\s*(\d+)\s*)?=\s*(TUBE|S_TYPE|LINE_DOT)\s*",
            token, flags=re.IGNORECASE
        )
        if not match:
            raise ValueError(
                f"Invalid terminal override '{token}'. Use ROW:START-END=TYPE, "
                "for example A:1-5=S_TYPE; A:6-10=LINE_DOT."
            )
        row_name, first_pin, last_pin, kind = match.groups()
        first_pin = int(first_pin)
        last_pin = int(last_pin) if last_pin else first_pin
        kind = kind.upper()
        if first_pin < 1 or last_pin < first_pin:
            raise ValueError(f"Invalid pin range in terminal override '{token}'.")
        for pin in range(first_pin, last_pin + 1):
            key = (row_name.strip().upper(), pin)
            if key in overrides:
                raise ValueError(f"Terminal override conflict for row {row_name.strip()} pin {pin}.")
            overrides[key] = kind
    return overrides


def generate_ctr_with_template(
    excel_path: str,
    template_dxf_path: str,
    output_dxf_path: str,
    arrangement: str = "HORIZONTAL",
    rack_title: str = "",
    requested_rows_per_page=None,
    terminal_type: str = "TUBE",
    terminal_overrides=None,
):
    terminal_type = (terminal_type or "TUBE").upper()
    if terminal_type not in TERMINAL_TYPES:
        raise ValueError("Unknown terminal type '%s'." % terminal_type)
    range_overrides = terminal_overrides or {}
    df_pins = load_sheet_with_header(excel_path, "CTR_Pin_Schedule", "CTR_Row")
    if df_pins.empty:
        raise ValueError("Could not find 'CTR_Row' header in sheet 'CTR_Pin_Schedule'.")

    # Validate the schedule and ensure all current label columns are available.
    missing_required = [c for c in ("CTR_Row", "Pin_No") if c not in df_pins.columns]
    if missing_required:
        raise ValueError("CTR_Pin_Schedule is missing required column(s): " + ", ".join(missing_required))
    df_pins = df_pins[df_pins["CTR_Row"].notna() & df_pins["Pin_No"].notna()].copy()
    label_columns = [
        "Top_Signal_Label", "Top_Text_Orientation", "Upper_Top_Cable_Label",
        "Bottom_Cable_Label", "Bottom_Circle_Tag", "Bottom_Signal_Label",
        "Bottom_Text_Orientation", "Lower_Bottom_Cable_Label",
    ]
    for col in label_columns:
        if col not in df_pins.columns:
            df_pins[col] = ""
    try:
        numeric_pins = pd.to_numeric(df_pins["Pin_No"], errors="raise")
    except Exception as exc:
        raise ValueError("Pin_No must contain whole-number pin values.") from exc
    if (numeric_pins <= 0).any() or ((numeric_pins % 1) != 0).any():
        raise ValueError("Pin_No must contain positive whole numbers.")
    df_pins["Pin_No"] = numeric_pins.astype(int)
    duplicates = df_pins.duplicated(subset=["CTR_Row", "Pin_No"], keep=False)
    if duplicates.any():
        dup_rows = df_pins.loc[duplicates, ["CTR_Row", "Pin_No"]].astype(str)
        examples = ", ".join(f"{r.CTR_Row}/{r.Pin_No}" for r in dup_rows.head(6).itertuples())
        raise ValueError(f"Duplicate pin number(s) found within CTR_Row: {examples}. Each row/pin pair must be unique.")
    for col in ("Top_Text_Orientation", "Bottom_Text_Orientation"):
        values = df_pins[col].fillna("").astype(str).str.strip().str.upper()
        invalid = values[~values.isin(["", "HORIZONTAL", "VERTICAL", "H", "V"])]
        if not invalid.empty:
            raise ValueError(f"{col} accepts only HORIZONTAL or VERTICAL (H/V are also accepted). Invalid: {invalid.iloc[0]}")

    tpl_doc = ezdxf.readfile(template_dxf_path)
    tpl_msp = tpl_doc.modelspace()
    frame_min_x, frame_min_y, frame_max_x, frame_max_y = detect_template_frame(tpl_msp)
    raw_w = frame_max_x - frame_min_x
    raw_h = frame_max_y - frame_min_y

    if raw_w <= 0 or raw_h <= 0:
        raise ValueError("Could not detect valid frame dimensions in template DXF.")

    out_doc = ezdxf.new(tpl_doc.dxfversion, setup=True)
    out_doc.units = units.MM
    msp = out_doc.modelspace()

    font_style = "ARIAL_REGULAR"
    if font_style not in out_doc.styles:
        out_doc.styles.add(font_style, font="arial.ttf")

    layer_name = "CTR_DRAWING"
    if layer_name not in out_doc.layers:
        out_doc.layers.add(layer_name, color=7)

    is_vertical = arrangement.upper() == "VERTICAL"

    if not is_vertical:
        # HORIZONTAL: real frame is landscape; title block occupies the bottom.
        sheet_w = raw_w
        sheet_h = raw_h
        border_margin_x = sheet_w * 0.045
        safe_x_min = border_margin_x + sheet_w * 0.015
        safe_x_max = sheet_w - border_margin_x
        title_block_top = sheet_h * 0.127  # derived from the supplied template's bottom title block
        safe_y_min = title_block_top + sheet_h * 0.045
        safe_y_max = sheet_h * 0.820  # reserve a clear band between rack title and first row
        title_y = sheet_h * 0.950
        max_rows_per_page = 6
        default_title = "PST RELAY RACK - 1 (E)"
    else:
        # VERTICAL: after -90 degree rotation, the original bottom title block
        # becomes the left-side title block.
        sheet_w = raw_h
        sheet_h = raw_w
        title_block_right = sheet_w * 0.127
        safe_x_min = title_block_right + sheet_w * 0.045
        safe_x_max = sheet_w - sheet_w * 0.045
        safe_y_min = sheet_h * 0.045
        safe_y_max = sheet_h - sheet_h * 0.045
        title_y = sheet_h * 0.955
        max_rows_per_page = 14
        default_title = "PST CTR RACK - 2 (E)"

    header_title = rack_title.strip() if rack_title.strip() else default_title
    safe_w = safe_x_max - safe_x_min
    safe_h = safe_y_max - safe_y_min
    if safe_w <= 0 or safe_h <= 0:
        raise ValueError("The detected template drawing area is too small.")

    # The user may choose a row capacity. The available drawing height is
    # divided evenly between that many rows, so row geometry scales with it.
    # Blank/zero means automatic capacity using the original comfortable size.
    min_comfortable_row_h = 24.0
    automatic_rows = max(1, min(max_rows_per_page, int(math.floor(safe_h / min_comfortable_row_h))))
    if requested_rows_per_page in (None, ""):
        rows_per_page = automatic_rows
    else:
        try:
            rows_per_page = int(requested_rows_per_page)
        except (TypeError, ValueError):
            raise ValueError("Rows per page must be a whole number.")
        if rows_per_page < 1 or rows_per_page > 50:
            raise ValueError("Rows per page must be between 1 and 50.")
        if safe_h / rows_per_page < min_comfortable_row_h:
            max_safe_rows = max(1, int(math.floor(safe_h / min_comfortable_row_h)))
            raise ValueError(
                f"{rows_per_page} rows per page would make the labels and terminals too crowded. "
                f"For this template, use {max_safe_rows} rows per page or fewer."
            )

    ctr_rows = list(dict.fromkeys(df_pins["CTR_Row"].astype(str).str.strip()))
    row_records_map = {}
    for r_name in ctr_rows:
        rdf = df_pins[df_pins["CTR_Row"].astype(str).str.strip() == r_name].copy()
        rdf["Pin_No_Int"] = rdf["Pin_No"].astype(float).astype(int)
        rdf = rdf.sort_values("Pin_No_Int")
        row_records = rdf.to_dict("records")
        seen_pins = set()
        for rec in row_records:
            pin_no = int(float(rec["Pin_No"]))
            if pin_no in seen_pins:
                raise ValueError(f"Duplicate pin number {pin_no} in CTR row '{r_name}'.")
            seen_pins.add(pin_no)
            excel_kind = clean_str(rec.get("Terminal_Type")).upper()
            if excel_kind and excel_kind not in TERMINAL_TYPES:
                raise ValueError(
                    f"CTR row '{r_name}', pin {pin_no}: Terminal_Type must be "
                    f"one of {', '.join(TERMINAL_TYPES)} (got '{excel_kind}')."
                )
            # Priority: per-pin Excel value > UI range override > global default.
            rec["_terminal_type"] = (
                excel_kind
                or range_overrides.get((str(r_name).strip().upper(), pin_no))
                or terminal_type
            )
        row_records_map[r_name] = row_records

    available_terminal_keys = {
        (str(row_name).strip().upper(), int(float(rec["Pin_No"])))
        for row_name, row_records in row_records_map.items()
        for rec in row_records
    }
    unknown_override_keys = sorted(set(range_overrides) - available_terminal_keys)
    if unknown_override_keys:
        examples = ", ".join(f"{row}:{pin}" for row, pin in unknown_override_keys[:8])
        raise ValueError(
            "Terminal override refers to row/pin values not present in CTR_Pin_Schedule: "
            f"{examples}. Check CTR_Row and Pin_No."
        )

    pages = [ctr_rows[i : i + rows_per_page] for i in range(0, len(ctr_rows), rows_per_page)]
    total_sheets = len(pages)

    base_margin = max(10.0, min(sheet_w, sheet_h) * 0.04)
    # Keep continuation-sheet frames clearly separated in AutoCAD modelspace.
    sheet_gap = max(sheet_w * 0.20, 50.0)

    for page_idx, page_rows in enumerate(pages):
        sheet_num = page_idx + 1
        sheet_origin_x = base_margin + page_idx * (sheet_w + sheet_gap)
        sheet_origin_y = base_margin

        # Import template entities and align detected frame strictly to (sheet_origin_x, sheet_origin_y)
        importer = Importer(tpl_doc, out_doc)
        imported_ents = []
        for ent in tpl_msp:
            # Skip tiny stray marks outside the detected main border
            try:
                e_ext = bbox.extents([ent])
                if e_ext.has_data:
                    if (
                        e_ext.extmax.x < frame_min_x - 2.0
                        or e_ext.extmin.x > frame_max_x + 2.0
                        or e_ext.extmax.y < frame_min_y - 2.0
                        or e_ext.extmin.y > frame_max_y + 2.0
                    ):
                        continue
            except Exception:
                pass
            importer.import_entity(ent, msp)
            imported_ents.append(msp[-1])
        importer.finalize()

        if not is_vertical:
            m = Matrix44.translate(
                sheet_origin_x - frame_min_x,
                sheet_origin_y - frame_min_y,
                0.0,
            )
        else:
            m = (
                Matrix44.translate(-frame_min_x, -frame_min_y, 0.0)
                @ Matrix44.z_rotate(-math.pi / 2.0)
                @ Matrix44.translate(sheet_origin_x, sheet_origin_y + raw_w, 0.0)
            )

        for ent in imported_ents:
            try:
                ent.transform(m)
            except Exception:
                pass
            if hasattr(ent.dxf, "color"):
                ent.dxf.color = 7

        update_sheet_number_texts(imported_ents, sheet_num, total_sheets)

        # Centered Top Rack Header
        title_x = sheet_origin_x + (safe_x_min + safe_x_max) / 2.0
        title_y_abs = sheet_origin_y + title_y
        title_h = max(4.2, safe_w * 0.017)
        msp.add_text(
            header_title,
            dxfattribs={"height": title_h, "style": font_style, "layer": layer_name},
        ).set_placement((title_x, title_y_abs), align=TextEntityAlignment.MIDDLE_CENTER)

        # Fit the complete pin run to the usable X area. The original logic
        # assumed exactly 30 pins; deriving the count prevents overflow when a
        # schedule contains a different maximum pin number.
        header_gap_x = safe_w * 0.065
        right_pad_x = safe_w * 0.035
        usable_pin_span = max(1.0, safe_w - header_gap_x - right_pad_x)
        max_pin_no = max(
            int(float(rec["Pin_No"]))
            for row_records in row_records_map.values()
            for rec in row_records
        )
        pin_intervals = max(1, max_pin_no - 1)
        pin_pitch = usable_pin_span / pin_intervals

        header_x = sheet_origin_x + safe_x_min + (header_gap_x * 0.30)
        first_pin_x = sheet_origin_x + safe_x_min + header_gap_x

        # Spread rows evenly through the usable Y area. Keep the same pitch on
        # continuation sheets, including a partially filled final sheet.
        row_pitch_y = safe_h / rows_per_page

        for r_idx, r_name in enumerate(page_rows):
            y_mid = sheet_origin_y + safe_y_max - ((r_idx + 0.5) * row_pitch_y)
            draw_fitted_ctr_row(
                msp=msp,
                records=row_records_map[r_name],
                row_name=r_name,
                header_x=header_x,
                first_pin_x=first_pin_x,
                y_mid=y_mid,
                pin_pitch=pin_pitch,
                row_pitch_y=row_pitch_y,
                is_vertical=is_vertical,
                font_style=font_style,
                layer_name=layer_name,
                terminal_type=terminal_type,
            )

    out_doc.saveas(output_dxf_path)
    return total_sheets


# Browser interface replaces the old Tkinter desktop window.
app = Flask(__name__)
app.secret_key = os.environ.get("CTR_APP_SECRET", "change-this-secret-before-deployment")
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024
BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "ctr_uploads"
OUTPUT_DIR = BASE_DIR / "ctr_outputs"
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)
TEMPLATE_FILES = {
    "ctr": BASE_DIR / "CTR_Relay_Input_Template.xlsx",
    "circuit": BASE_DIR / "Relay_Rack_Circuit_Input_Template.xlsx",
}


@app.get("/download-template/<kind>")
def download_template(kind):
    path = TEMPLATE_FILES.get((kind or "").lower())
    if not path or not path.exists():
        flash("The requested Excel template is not available.", "error")
        return redirect(url_for("index"))
    return send_file(path, as_attachment=True, download_name=path.name,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

PAGE = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CTR Drawing Generator</title><style>
:root{color-scheme:dark;--bg:#0b1220;--panel:#121d30;--line:#263750;--muted:#9fb0c7;--text:#edf4ff}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 15% 0%,#173052 0,transparent 35%),var(--bg);color:var(--text);font:15px/1.5 Inter,Segoe UI,Arial,sans-serif}
main{max-width:900px;margin:48px auto;padding:0 20px}.hero{margin-bottom:24px}.eyebrow{color:#8fc5ff;text-transform:uppercase;letter-spacing:.14em;font-size:12px;font-weight:700}
h1{font-size:clamp(28px,5vw,42px);line-height:1.1;margin:10px 0}.sub{color:var(--muted);max-width:680px}
.panel{background:rgba(18,29,48,.94);border:1px solid var(--line);border-radius:18px;padding:26px;box-shadow:0 18px 60px #0005}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:18px}.field{margin-bottom:20px}label{display:block;font-weight:650;margin-bottom:8px}.hint{display:block;color:var(--muted);font-size:12px;margin-top:6px}
input[type=file],input[type=text],textarea{width:100%;border:1px solid #344963;background:#0c1728;color:var(--text);padding:13px;border-radius:10px}input[type=file]{padding:11px}textarea{border:1px solid #344963;background:#0c1728;color:var(--text);padding:13px;border-radius:10px;min-height:76px;resize:vertical}
.radio{display:flex;gap:12px;flex-wrap:wrap}.choice{border:1px solid #344963;border-radius:10px;padding:12px 16px;display:flex;gap:9px;align-items:center;flex:1;min-width:220px;background:#0c1728}
button{border:0;border-radius:11px;background:linear-gradient(135deg,#2787ef,#56b4ff);color:#061426;font-weight:800;padding:15px 22px;font-size:15px;cursor:pointer;width:100%;margin-top:6px}
.notice{background:#102b25;border:1px solid #22664f;color:#b8f4d8;border-radius:10px;padding:12px 14px;margin-bottom:16px}.error{background:#351c24;border-color:#79394a;color:#ffd0d8}
.footer{color:var(--muted);font-size:12px;margin-top:18px}.pill{display:inline-block;color:#a9d4ff;background:#16304d;border-radius:99px;padding:4px 9px;font-size:12px}a{color:#8fc5ff;font-weight:650}details.schema{margin-top:18px;border:1px solid var(--line);border-radius:12px;padding:14px;background:#0c1728}details.schema summary{cursor:pointer;font-weight:700;color:#b8d9ff}details.schema p{color:var(--muted);font-size:13px;margin:8px 0}
@media(max-width:650px){main{margin:24px auto}.panel{padding:18px}.grid{grid-template-columns:1fr}}
</style></head><body><main><div class="hero"><div class="eyebrow">Railway engineering · CAD automation</div>
<h1>CTR Drawing Generator</h1><p class="sub">Upload your CTR Excel schedule or relay-rack circuit workbook and DXF title-block template. Generate AutoCAD drawings with guided input sheets, grouped cable labels, relay cells and circuit blocks.</p><span class="pill">Excel → AutoCAD DXF</span><div style="margin-top:14px;display:flex;gap:12px;flex-wrap:wrap"><a href="{{ url_for('download_template', kind='ctr') }}">Download CTR Relay Excel Template</a><a href="{{ url_for('download_template', kind='circuit') }}">Download Relay Circuit Excel Template</a></div><p class="hint">Each workbook includes a READ_ME_FIRST sheet describing every column, accepted values and drawing behaviour. Replace example rows before production.</p></div>
<section class="panel">{% with messages = get_flashed_messages(with_categories=true) %}{% for category,message in messages %}<div class="notice {{ 'error' if category=='error' else '' }}">{{message}}</div>{% endfor %}{% endwith %}
<form method="post" action="{{ url_for('generate') }}" enctype="multipart/form-data"><div class="field"><label>0. What do you want to generate?</label><div class="radio"><label class="choice"><input type="radio" name="mode" value="CTR" checked onchange="toggleMode()"> CTR rows (A to P terminal strips)</label><label class="choice"><input type="radio" name="mode" value="CIRCUIT" onchange="toggleMode()"> Relay-rack circuit layout (B24V / N24V / relays / blocks)</label></div><span class="hint">The circuit option reads the Relay Rack Circuit workbook (Power_Groups, Relay_Strip, Rack_Blocks sheets).</span></div>
<div class="grid">
<div class="field"><label for="excel">1. CTR Excel schedule (.xlsx)</label><input id="excel" name="excel" type="file" accept=".xlsx" required><span class="hint">CTR mode: needs the CTR_Pin_Schedule sheet. Circuit mode: needs the circuit sheets.</span></div>
<div class="field"><label for="template">2. AutoCAD title-block template (.dxf)</label><input id="template" name="template" type="file" accept=".dxf" required><span class="hint">The uploaded template is reused for each continuation sheet.</span></div></div>
<div class="field"><label for="title">3. Rack header title</label><input id="title" name="title" type="text" value="PST RELAY RACK - 1 (E)" maxlength="120"><span class="hint circuit-only">Leave blank to use Rack_Title from the circuit workbook.</span></div>
<div class="field ctr-only"><label>4. Drawing orientation</label><div class="radio"><label class="choice"><input type="radio" name="orientation" value="HORIZONTAL" checked> Horizontal · Landscape</label><label class="choice"><input type="radio" name="orientation" value="VERTICAL"> Vertical · Portrait</label></div><span class="hint">Choose the orientation that matches your template.</span></div>
<div class="field ctr-only"><label>5. Default terminal type</label><div class="radio"><label class="choice"><input type="radio" name="terminal_type" value="TUBE" checked> Tube terminal</label><label class="choice"><input type="radio" name="terminal_type" value="S_TYPE"> S-type terminal</label><label class="choice"><input type="radio" name="terminal_type" value="LINE_DOT"> Line terminal (dots)</label></div><span class="hint">This is the default symbol for every CTR pin unless an Excel per-pin value or row/pin override below changes it.</span></div><div class="field ctr-only"><label for="terminal_overrides">Optional terminal changes by row and pin range</label><textarea id="terminal_overrides" name="terminal_overrides" placeholder="A:1-5=S_TYPE; A:6-10=LINE_DOT"></textarea><span class="hint">The selected terminal type above is the default for every pin. Enter only exceptions here. Example: A:1-5=S_TYPE changes pins 1–5 in row A; A:6-10=LINE_DOT changes pins 6–10. Unlisted pins keep the default. You can also set Terminal_Type per pin in the CTR Excel sheet.</span></div>
<div class="field ctr-only"><label for="rows_per_page">6. Rows per template page</label><input id="rows_per_page" name="rows_per_page" type="number" min="1" max="50" step="1" placeholder="Leave blank for automatic sizing"><span class="hint">Enter the number of CTR rows you want on each sheet. The application adjusts row spacing and diagram sizing to fit. Leave blank to use automatic capacity. If the sheet fills, remaining rows continue on the next template.</span></div>
<button id="go" type="submit">Generate AutoCAD drawing</button></form></section>
<details class="schema"><summary>Input columns and drawing rules — quick reference</summary>
<p><b>CTR sheet (CTR_Pin_Schedule):</b> CTR_Row, Pin_No, Top_Signal_Label, Top_Text_Orientation, Upper_Top_Cable_Label, Bottom_Cable_Label, Bottom_Circle_Tag, Bottom_Signal_Label, Bottom_Text_Orientation, Lower_Bottom_Cable_Label, Terminal_Type (optional per-pin override).</p>
<p>Top/bottom signal labels are grouped only across consecutive pins with the same label and orientation. Upper and bottom cable labels are grouped across consecutive pins. Bottom_Circle_Tag adds the continuation marker; Lower_Bottom_Cable_Label is a separate lowest label tier. Optional Terminal_Type may be set per pin to TUBE, S_TYPE or LINE_DOT; blank cells use the default selected in the form.</p>
<p><b>Circuit workbook:</b> Rack_Header controls the title; Power_Groups defines B24V hooks/N24V tubes and bus labels; Relay_Strip defines relay cells and up to four text lines per relay; Rack_Blocks defines BOX, POWER_PAIR and SWITCH_3POS blocks; Circuit_Settings contains optional numeric sizing overrides.</p>
<p>Download the matching workbook above and read its READ_ME_FIRST tab for all column definitions, valid values and examples. Replace all sample data before use.</p></details>
<p class="footer">The generated DXF should be checked against the approved source schedule and the title-block before engineering use.</p></main><script>function toggleMode(){var c=document.querySelector('input[name=mode]:checked').value==='CTR';document.querySelectorAll('.ctr-only').forEach(function(e){e.style.display=c?'':'none'});document.querySelectorAll('.circuit-only').forEach(function(e){e.style.display=c?'none':''});document.getElementById('go').textContent=c?'Generate CTR drawing':'Generate circuit layout drawing'}window.onload=toggleMode;</script></body></html>'''


def allowed_file(filename, extension):
    return "." in filename and filename.rsplit(".", 1)[1].lower() == extension


@app.get("/")
def index():
    return render_template_string(PAGE)


@app.post("/generate")
def generate():
    excel = request.files.get("excel")
    template = request.files.get("template")
    mode = request.form.get("mode", "CTR").upper()
    terminal_type = request.form.get("terminal_type", "TUBE").upper()
    if terminal_type not in TERMINAL_TYPES:
        terminal_type = "TUBE"
    try:
        terminal_overrides = parse_terminal_override_rules(
            request.form.get("terminal_overrides", "")
        )
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("index"))
    orientation = request.form.get("orientation", "HORIZONTAL").upper()
    rack_title = request.form.get("title", "").strip()
    rows_per_page_raw = request.form.get("rows_per_page", "").strip() if mode == "CTR" else ""
    if rows_per_page_raw:
        try:
            rows_per_page_value = int(rows_per_page_raw)
            if not 1 <= rows_per_page_value <= 50:
                raise ValueError
        except ValueError:
            flash("Rows per page must be a whole number between 1 and 50.", "error")
            return redirect(url_for("index"))
    else:
        rows_per_page_value = None
    if mode not in {"CTR", "CIRCUIT"}:
        flash("Choose a valid generation mode.", "error")
        return redirect(url_for("index"))
    if mode == "CIRCUIT":
        orientation = "HORIZONTAL"
    if orientation not in {"HORIZONTAL", "VERTICAL"}:
        flash("Choose a valid drawing orientation.", "error")
        return redirect(url_for("index"))
    if not excel or not excel.filename or not allowed_file(excel.filename, "xlsx"):
        flash("Please upload a valid .xlsx CTR schedule.", "error")
        return redirect(url_for("index"))
    if not template or not template.filename or not allowed_file(template.filename, "dxf"):
        flash("Please upload a valid .dxf title-block template.", "error")
        return redirect(url_for("index"))

    job_id = uuid.uuid4().hex
    excel_path = UPLOAD_DIR / f"{job_id}_{secure_filename(excel.filename)}"
    template_path = UPLOAD_DIR / f"{job_id}_{secure_filename(template.filename)}"
    prefix = "CIRCUIT" if mode == "CIRCUIT" else f"CTR_{orientation}"
    output_path = OUTPUT_DIR / f"{prefix}_{job_id[:8]}.dxf"
    try:
        excel.save(excel_path)
        template.save(template_path)
        if mode == "CIRCUIT":
            generate_circuit_layout(
                str(excel_path), str(template_path), str(output_path),
                detect_template_frame, update_sheet_number_texts, rack_title,
            )
        else:
            generate_ctr_with_template(
                str(excel_path), str(template_path), str(output_path),
                orientation, rack_title, rows_per_page_value, terminal_type,
                terminal_overrides,
            )
        return send_file(output_path, as_attachment=True, download_name=f"{prefix}_OUTPUT.dxf", mimetype="application/dxf")
    except Exception as exc:
        app.logger.exception("CTR drawing generation failed")
        flash(f"Generation failed: {exc}", "error")
        return redirect(url_for("index"))
    finally:
        for path in (excel_path, template_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    # Start the app, then open http://127.0.0.1:5000 in a browser.
    app.run(host="127.0.0.1", port=5000, debug=False)
