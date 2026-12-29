"""
Draws the current mapping as an SVG: the T.16000M stick(s) on the sides,
a Switch Pro Controller in the middle, and what every stick input presses
on it. web_portal.py serves it at /diagram.svg, so it always shows the
mapping, stick mode (one or two sticks) and two-stick style in use right
now. Pure string building - no dependencies beyond the project's own.
"""

from xml.sax.saxutils import escape

import config_store
import stick_engine
from switch_bridge import XBOX_TO_SWITCH

WIDTH = 1800

# Switch button -> what it does in Star Wars Episode I: Racer's Racing
# control scheme, shown in podracer mode.
RACER_ACTIONS = {
    "ZR": "Accelerate",
    "ZL": "Slide",
    "Y": "Slide",
    "B": "Air brakes",
    "A": "Boost (once charged)",
    "R": "Repair",
    "L": "Look behind",
    "X": "Weapon / taunt",
    "PLUS": "Pause",
    "DPAD_UP": "Change view",
    "DPAD_DOWN": "Change view",
    "MINUS": "Map",
}

SWITCH_LABELS = {
    "LEFT_TRIGGER": "ZL", "RIGHT_TRIGGER": "ZR", "MINUS": "−", "PLUS": "+", "HOME": "Home", "CAPTURE": "Capture",
    "DPAD_UP": "D-pad ↑", "DPAD_DOWN": "D-pad ↓", "DPAD_LEFT": "D-pad ←", "DPAD_RIGHT": "D-pad →",
    "LEFT_THUMB": "L-stick click", "RIGHT_THUMB": "R-stick click",
}

HAT_ARROWS = {
    "0,1": "↑", "0,-1": "↓", "-1,0": "←", "1,0": "→",
    "-1,1": "↖", "1,1": "↗", "-1,-1": "↙", "1,-1": "↘",
}

STYLE = """
  :root { --bg:#14171c; --card:#1e232b; --line:#3a4451; --text:#e8ecf1; --muted:#95a0ae;
          --left:#4f9cff; --right:#ff9f43; --both:#b48cff; --dim:#262c36; }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f2f4f7; --card:#ffffff; --line:#c3cad4; --text:#18202b; --muted:#5d6877;
            --left:#1f6fe0; --right:#d9730d; --both:#7a4fd0; --dim:#e6e9ee; }
  }
  svg { background: var(--bg); }
  text { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; fill: var(--text); }
  .muted { fill: var(--muted); }
  .title { font-size: 34px; font-weight: 700; }
  .sub { font-size: 20px; fill: var(--muted); }
  .h { font-size: 19px; font-weight: 700; letter-spacing: .04em; fill: var(--muted); }
  .lbl { font-size: 17px; }
  .big { font-size: 20px; font-weight: 700; }
  .card { fill: var(--card); stroke: var(--line); stroke-width: 2; }
  .body { fill: var(--dim); stroke: var(--line); stroke-width: 3; }
  .part { fill: var(--card); stroke: var(--line); stroke-width: 2.5; }
  .lead { fill: none; stroke-width: 2; stroke-dasharray: 5 4; opacity: .8; }
  .left { fill: var(--left); } .right { fill: var(--right); } .both { fill: var(--both); }
  .sl { stroke: var(--left); } .sr { stroke: var(--right); } .sb { stroke: var(--both); }
  .on { stroke-width: 4; }
"""


def switch_name(target):
    """Config target (Xbox naming) -> Switch button key, e.g. "A" -> "B"."""
    if target in ("LEFT_TRIGGER", "RIGHT_TRIGGER"):
        return "ZL" if target == "LEFT_TRIGGER" else "ZR"
    return XBOX_TO_SWITCH.get(target, target)


def switch_label(target):
    key = switch_name(target)
    return SWITCH_LABELS.get(key, SWITCH_LABELS.get(target, key))


def stick_inputs(config, mode, duo_style):
    """{side: {"buttons": {index_str: target}, "hat": {dir: target}}} as the
    engine applies them right now."""
    trigger = str(config["trigger_button"])
    if mode == config_store.MODE_SINGLE:
        return {"single": {"buttons": {**config["single_buttons"], trigger: "RIGHT_TRIGGER"}, "hat": config["single_hat"]}}
    sides = {}
    for side, trigger_target in (("left", "LEFT_TRIGGER"), ("right", "RIGHT_TRIGGER")):
        if duo_style == config_store.DUO_PODRACER:
            buttons = stick_engine.podracer_buttons(config, side)
        else:
            buttons = {**config[side + "_buttons"], trigger: trigger_target}
        sides[side] = {"buttons": buttons, "hat": config[side + "_hat"]}
    return sides


def input_name(config, index_str):
    index = int(index_str)
    if index == config["trigger_button"]:
        return "Trigger"
    if index <= 3:
        return f"Button {index}"
    return f"Base {index}"


class Svg:
    def __init__(self):
        self.parts = []

    def add(self, markup):
        self.parts.append(markup)

    def text(self, x, y, content, cls="lbl", anchor="start", extra=""):
        self.add(f'<text x="{x:.0f}" y="{y:.0f}" class="{cls}" text-anchor="{anchor}" {extra}>{escape(content)}</text>')

    def lead(self, points, side_cls):
        path = " ".join(f"{'M' if i == 0 else 'L'}{x:.0f},{y:.0f}" for i, (x, y) in enumerate(points))
        self.add(f'<path d="{path}" class="lead {side_cls}"/>')


def draw_stick(svg, cx, top, side_cls, title, port):
    """A front view of a T.16000M. Returns where each part is, for leaders."""
    s = svg
    s.text(cx, top, title, "big", "middle")
    if port:
        s.text(cx, top + 24, f"USB port {port}", "sub", "middle")
    y = top + 50
    # head, grip, shaft, base
    s.add(f'<path class="body" d="M{cx - 70},{y + 150} Q{cx - 92},{y + 40} {cx - 60},{y + 20} Q{cx},{y - 12} {cx + 60},{y + 20} '
          f'Q{cx + 92},{y + 40} {cx + 70},{y + 150} L{cx + 52},{y + 330} Q{cx},{y + 350} {cx - 52},{y + 330} Z"/>')
    s.add(f'<rect class="body" x="{cx - 24}" y="{y + 340}" width="48" height="50" rx="6"/>')
    s.add(f'<rect class="body" x="{cx - 150}" y="{y + 385}" width="300" height="70" rx="22"/>')
    parts = {
        "hat": (cx, y + 52),
        "1": (cx, y + 112),
        "2": (cx - 46, y + 82),
        "3": (cx + 46, y + 82),
        "trigger": (cx, y + 185),
        "axes": (cx, y + 270),
        "throttle": (cx - 105, y + 420),
    }
    hx, hy = parts["hat"]
    s.add(f'<circle class="part" cx="{hx}" cy="{hy}" r="20"/>')
    for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
        s.add(f'<circle class="{side_cls}" cx="{hx + dx * 11}" cy="{hy + dy * 11}" r="3"/>')
    for key in ("1", "2", "3"):
        bx, by = parts[key]
        s.add(f'<circle class="part" cx="{bx}" cy="{by}" r="14"/>')
        s.text(bx, by + 6, key, "lbl", "middle")
    tx, ty = parts["trigger"]
    s.add(f'<rect class="part" x="{tx - 16}" y="{ty - 26}" width="32" height="52" rx="12"/>')
    s.text(tx, ty + 6, "T", "lbl", "middle")
    ax, ay = parts["axes"]
    s.add(f'<path d="M{ax},{ay - 34} L{ax},{ay + 34} M{ax - 34},{ay} L{ax + 34},{ay}" class="lead {side_cls.replace("left", "sl").replace("right", "sr").replace("both", "sb")}" '
          f'style="stroke-dasharray:none;stroke-width:3"/>')
    for px, py in ((ax, ay - 40), (ax, ay + 40), (ax - 40, ay), (ax + 40, ay)):
        s.add(f'<circle class="{side_cls}" cx="{px}" cy="{py}" r="5"/>')
    thx, thy = parts["throttle"]
    s.add(f'<rect class="part" x="{thx - 30}" y="{thy - 8}" width="60" height="16" rx="8"/>')
    s.add(f'<rect class="{side_cls}" x="{thx - 6}" y="{thy - 13}" width="12" height="26" rx="4"/>')
    for i in range(6):
        for base_y in (y + 405, y + 435):
            s.add(f'<circle class="part" cx="{cx + 10 + i * 24}" cy="{base_y}" r="7"/>')
    return parts


def callouts(svg, parts, entries, x, anchor, side_cls, top):
    """Labels in a column at x, each with a leader to its stick part.
    entries: [(part_key, label, value)]."""
    line_cls = {"left": "sl", "right": "sr", "both": "sb"}[side_cls]
    y = top
    for part, label, value in entries:
        px, py = parts[part]
        text_x = x
        edge = x + 330 if anchor == "start" else x - 330
        svg.text(text_x, y, label, "muted lbl", anchor)
        svg.text(text_x, y + 22, value, "big", anchor)
        joint = edge + (14 if anchor == "start" else -14)
        svg.lead([(edge, y + 8), (joint, y + 8), (px, py)], line_cls)
        y += 58
    return y


def stick_entries(config, inputs, side, mode, duo_style, podracer):
    """Callout rows for one stick: hat, top buttons, trigger, axes, throttle."""
    entries = []
    hat = inputs["hat"]
    for direction, arrow in HAT_ARROWS.items():
        if direction in hat:
            entries.append(("hat", f"Hat {arrow}", action_text(hat[direction], podracer)))
    buttons = inputs["buttons"]
    trigger = str(config["trigger_button"])
    for key in ("1", "2", "3"):
        entries.append((key, f"Button {key}", action_text(buttons[key], podracer) if key in buttons else "—"))
    entries.append(("trigger", "Trigger", action_text(buttons[trigger], podracer) if trigger in buttons else "—"))
    if podracer:
        entries.append(("axes", "Forward / back", f"{'Left' if side == 'left' else 'Right'} engine"))
        entries.append(("axes", "Lean left / right", "Roll (with the other stick)"))
        sens = "Steering sensitivity" if config["throttle_sensitivity"] else "Not used"
    else:
        stick = "L stick" if side in ("left", "single") else "R stick"
        inverted = config["invert_y_right" if side == "right" else "invert_y_left"]
        entries.append(("axes", "Tilt", stick + ("" if inverted else " (up/down flipped)")))
        sens = f"{stick} sensitivity" if config["throttle_sensitivity"] else "Not used"
    entries.append(("throttle", "Throttle slider", sens))
    return entries


def action_text(target, podracer):
    label = switch_label(target)
    action = RACER_ACTIONS.get(switch_name(target)) if podracer else None
    return f"{label} · {action}" if action else label


def draw_base_table(svg, config, inputs, x, y, side_cls, podracer, title):
    svg.text(x, y, f"{title.upper()}: BASE BUTTONS", "h")
    trigger = config["trigger_button"]
    keys = sorted((k for k in inputs["buttons"] if int(k) > 3 and int(k) != trigger), key=int)
    for i, key in enumerate(keys):
        col, row = divmod(i, 6)
        bx, by = x + col * 400, y + 40 + row * 32
        svg.add(f'<circle class="{side_cls}" cx="{bx + 8}" cy="{by - 6}" r="5"/>')
        svg.text(bx + 22, by, f"Base {key}:  {action_text(inputs['buttons'][key], podracer)}", "lbl")
    if not keys:
        svg.text(x, y + 40, "none mapped", "muted lbl")


CONTROLLER_BUTTONS = {
    # Switch key: (x, y, shape, label) relative to the controller centre
    "ZL": (-175, -165, "shoulder", "ZL"), "L": (-175, -128, "shoulder", "L"),
    "ZR": (175, -165, "shoulder", "ZR"), "R": (175, -128, "shoulder", "R"),
    "MINUS": (-55, -65, "small", "−"), "PLUS": (55, -65, "small", "+"),
    "CAPTURE": (-38, -18, "small", "◻"), "HOME": (38, -18, "small", "⌂"),
    "X": (150, -82, "face", "X"), "A": (188, -45, "face", "A"),
    "B": (150, -8, "face", "B"), "Y": (112, -45, "face", "Y"),
    "DPAD_UP": (-80, 22, "dpad", "↑"), "DPAD_DOWN": (-80, 82, "dpad", "↓"),
    "DPAD_LEFT": (-110, 52, "dpad", "←"), "DPAD_RIGHT": (-50, 52, "dpad", "→"),
    "L_STICK": (-150, -45, "stick", "L"), "R_STICK": (80, 52, "stick", "R"),
}


def draw_controller(svg, cx, cy, owners):
    """owners: {switch key: css class of whoever presses it} for colouring."""
    s = svg
    for key in ("ZL", "L", "ZR", "R"):
        bx, by, _, label = CONTROLLER_BUTTONS[key]
        cls = owners.get(key)
        stroke = f' class="part on {"s" + cls[0]}"' if cls else ' class="part"'
        s.add(f'<rect{stroke} x="{cx + bx - 60}" y="{cy + by - 15}" width="120" height="30" rx="14"/>')
        s.text(cx + bx, cy + by + 7, label, "big", "middle")
    s.add(f'<path class="body" d="M{cx - 205},{cy - 110} Q{cx - 250},{cy - 112} {cx - 262},{cy - 40} L{cx - 285},{cy + 130} '
          f'Q{cx - 292},{cy + 200} {cx - 228},{cy + 196} Q{cx - 188},{cy + 190} {cx - 165},{cy + 130} L{cx - 128},{cy + 100} '
          f'L{cx + 128},{cy + 100} L{cx + 165},{cy + 130} Q{cx + 188},{cy + 190} {cx + 228},{cy + 196} Q{cx + 292},{cy + 200} {cx + 285},{cy + 130} '
          f'L{cx + 262},{cy - 40} Q{cx + 250},{cy - 112} {cx + 205},{cy - 110} Q{cx},{cy - 132} {cx - 205},{cy - 110} Z"/>')
    for key, (bx, by, shape, label) in CONTROLLER_BUTTONS.items():
        if shape == "shoulder":
            continue
        x, y = cx + bx, cy + by
        cls = owners.get(key)
        ring = f'part on {"s" + cls[0]}' if cls else "part"
        r = {"small": 13, "face": 18, "dpad": 15, "stick": 32}[shape]
        if shape == "dpad":
            s.add(f'<rect class="{ring}" x="{x - r}" y="{y - r}" width="{2 * r}" height="{2 * r}" rx="5"/>')
        else:
            s.add(f'<circle class="{ring}" cx="{x}" cy="{y}" r="{r}"/>')
        s.text(x, y + 7, label, "big" if shape != "small" else "lbl", "middle")


def owner_class(sides):
    if len(sides) > 1:
        return "both"
    return "right" if "right" in sides else "left"


def render(config, config_name, mode, duo_style, ports=(None, None)):
    podracer = mode == config_store.MODE_DUO and duo_style == config_store.DUO_PODRACER
    two_player = mode == config_store.MODE_DUO and duo_style == config_store.DUO_TWO_PLAYER
    if two_player:
        mode = config_store.MODE_SINGLE  # the layout of both sticks, so it's drawn once
    inputs = stick_inputs(config, mode, duo_style)

    # Who presses which Switch button: {switch key: [(side, input label)]}
    pressed_by = {}
    for side, data in inputs.items():
        for key, target in sorted(data["buttons"].items(), key=lambda item: int(item[0])):
            pressed_by.setdefault(switch_name(target), []).append((side, input_name(config, key)))
        for direction, target in data["hat"].items():
            pressed_by.setdefault(switch_name(target), []).append((side, "Hat " + HAT_ARROWS.get(direction, direction)))
    if podracer:
        pressed_by.setdefault("ZR", []).insert(0, ("both", "Thrust ≥ 25%"))
        pressed_by.setdefault("B", []).insert(0, ("both", "Both pulled back"))
        sticks = {"L_STICK": ("both", "Steer: left engine − right engine. Pushed up while either one is fully forward (charges boost)."),
                  "R_STICK": ("both", "Roll: both sticks leaned left or right.")}
    elif mode == config_store.MODE_SINGLE:
        sticks = {"L_STICK": ("left", "Stick tilt.")}
    else:
        sticks = {"L_STICK": ("left", "Left stick tilt."), "R_STICK": ("right", "Right stick tilt.")}

    owners = {key: owner_class({"left" if side == "single" else side for side, _ in srcs}) for key, srcs in pressed_by.items()}
    owners.update({key: side for key, (side, _) in sticks.items()})

    order = ["ZR", "ZL", "R", "L", "A", "B", "X", "Y", "DPAD_UP", "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT",
             "LEFT_THUMB", "RIGHT_THUMB", "PLUS", "MINUS", "HOME", "CAPTURE"]
    rows = [(key, pressed_by[key]) for key in order if key in pressed_by]
    per_column = (len(rows) + 1) // 2
    table_top = 1150
    box_top = table_top + 50 + per_column * 44 + 20
    height = box_top + (130 if podracer else 0)

    svg = Svg()
    svg.add(f'<rect width="{WIDTH}" height="{height}" style="fill:var(--bg)"/>')
    if two_player:
        style_name, legend = "2-player", "each stick is a controller of its own, and both work like this"
    else:
        style_name = "Podracing" if podracer else ("Single stick" if mode == config_store.MODE_SINGLE else "Standard")
        legend = "blue = left stick, orange = right stick, purple = both sticks together"
    svg.text(40, 58, "Sticks → Switch Pro Controller", "title")
    svg.text(40, 92, f"Mapping “{config_name}”  ·  {style_name} mode  ·  {legend}", "sub")

    # sticks with callouts, and their base buttons below
    top = 150
    if two_player:
        layout = [("single", 470, 40, "start", "left", "Each player's stick", None, 40)]
    elif mode == config_store.MODE_SINGLE:
        layout = [("single", 470, 40, "start", "left", "Single stick", ports[0], 40)]
    else:
        layout = [("left", 470, 40, "start", "left", "Left stick", ports[0], 40),
                  ("right", 1330, 1760, "end", "right", "Right stick", ports[1], 960)]
    for side, cx, col_x, anchor, cls, title, port, table_x in layout:
        parts = draw_stick(svg, cx, top, cls, title, port)
        callouts(svg, parts, stick_entries(config, inputs[side], side, mode, duo_style, podracer), col_x, anchor, cls, top + 10)
        draw_base_table(svg, config, inputs[side], table_x, 880, cls, podracer, title)

    # controller, and what moves its sticks
    ccx, ccy = 900, 330
    svg.text(ccx, 130, "SWITCH PRO CONTROLLER", "h", "middle")
    draw_controller(svg, ccx, ccy, owners)
    y = 590
    for key, (side, what) in sticks.items():
        name = "L stick" if key == "L_STICK" else "R stick"
        svg.text(ccx - 290, y, name, "big")
        for i, line in enumerate(wrap(what, 46)):
            svg.text(ccx - 190, y + i * 24, line, f"lbl {side}")
        y += 30 + 24 * len(wrap(what, 46))

    # Switch button -> everything that presses it
    svg.text(40, table_top, "WHAT PRESSES EACH SWITCH BUTTON", "h")
    for i, (key, srcs) in enumerate(rows):
        col, row = divmod(i, per_column)
        x, y = 40 + col * 880, table_top + 46 + row * 44
        action = RACER_ACTIONS.get(key) if podracer else None
        svg.text(x, y, SWITCH_LABELS.get(key, key), "big")
        if action:
            svg.text(x + 120, y, action, "lbl muted")
        shown = []
        for side, what in srcs[:5]:
            cls = "left" if side in ("left", "single") else side
            who = {"left": "L ", "right": "R ", "single": "", "both": ""}[side]
            shown.append(f'<tspan class="{cls}">{escape(who + what)}</tspan>')
        more = f'<tspan class="muted">  +{len(srcs) - 5} more</tspan>' if len(srcs) > 5 else ""
        joined = '<tspan class="muted"> · </tspan>'.join(shown)
        svg.add(f'<text x="{x + 330}" y="{y}" class="lbl">{joined}{more}</text>')

    if podracer:
        svg.add(f'<rect class="card" x="40" y="{box_top}" width="{WIDTH - 80}" height="100" rx="14"/>')
        svg.text(64, box_top + 38, "Podracing: each stick is one engine. Push one further forward than the other to steer; "
                 "forward thrust holds ZR.", "big")
        svg.text(64, box_top + 72, "Either stick fully forward also charges the boost (L stick up); then press right stick button 1 to boost. "
                 "Both pulled back = air brakes. Lean both sideways = roll.", "lbl")

    body = "\n".join(svg.parts)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" width="{WIDTH}" height="{height}">'
            f"<style>{STYLE}</style>\n{body}\n</svg>")


def wrap(text, width):
    lines, line = [], ""
    for word in text.split():
        if line and len(line) + 1 + len(word) > width:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    return lines + [line] if line else lines
