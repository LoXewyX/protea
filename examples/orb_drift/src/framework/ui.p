// Reusable presentation pieces shared by the HUD and every screen:
// background stars, hearts, stat cells, volume rows and small icons.

use std::{gfx::{mix, rgb}, math::{cos, sin}};

use game::{App, number_width, text_width};

use orb_drift::core::{HEIGHT, WIDTH};

// A flat button with an explicit size. The stock widget derives its width from
// the label, which makes a column of buttons look ragged; menus pass one size
// for every entry so the group reads as a single control.
// Returns bit 0 when hovered and bit 1 when clicked; packing the two booleans
// keeps the helper inside the six argument registers used by the backend.
const {BUTTON_HOVER: i64 = 1, BUTTON_CLICK: i64 = 2};

pub fn button_hovered(flags: i64) -> bool {
    flags & BUTTON_HOVER != 0
}

pub fn button_clicked(flags: i64) -> bool {
    flags & BUTTON_CLICK != 0
}

pub fn button_sized(app: &mut App, center_x: i64, y: i64, label: &str, width: i64) -> i64 {
    let {
        height: i64 = 40,
        label_width: i64 = label |> text_width(2),
        x: i64 = center_x - width / 2,
        base: u32 = 24 |> rgb(52, 96),
        hot_color: u32 = 40 |> rgb(150, 210),
        hot: bool = app.hovered(x, y, width, height)
    };
    var {face: u32 = base, edge: u32 = base |> mix(255 |> rgb(255, 255), 0.25)};
    if hot {
        face = hot_color;
        edge = hot_color |> mix(255 |> rgb(255, 255), 0.55);
    }
    app.{
        x |> fill_rect(y, width, height, face),
        x |> rect(y, width, height, edge),
        x + 1 |> rect(y + 1, width - 2, height - 2, face |> mix(0 |> rgb(0, 0), 0.18)),
        2 |> text_size(),
        x + (width - label_width) / 2 |> text(y + (height - 14) / 2, label, 236 |> rgb(248, 255)),
        1 |> text_size(),
    }
    if hot {
        ret if app.input.clicked { BUTTON_HOVER | BUTTON_CLICK } else { BUTTON_HOVER }
    }
    0
}

pub fn draw_stars(app: &mut App, star_x: &f64[], star_y: &f64[], star_phase: &f64[]) {
    var index: i64 = 0;
    while index < *star_x |> len() {
        let {
            twinkle: f64 = 0.55 + 0.45 * (app.time * 1.7 + (*star_phase)[index] |> sin()),
            shade: i64 = (90.0 * twinkle) as i64,
            color: u32 = shade |> rgb(shade + 18, shade + 46),
            size: i64 = 1 + ((*star_phase)[index] as i64 & 1)
        };
        app.fill_rect((*star_x)[index] as i64, (*star_y)[index] as i64, size, size, color);
        index += 1;
    }
}

// Number with a one-pixel dark outline, so a count stays readable on top of
// the card art without adding a full panel behind it.
pub fn draw_number_stroked(app: &mut App, x: i64, y: i64, value: i64, color: u32, scale: i64) {
    let outline: u32 = 8 |> rgb(10, 22);
    app.{
        x - 1 |> number(y, value, outline, scale),
        x + 1 |> number(y, value, outline, scale),
        x |> number(y - 1, value, outline, scale),
        x |> number(y + 1, value, outline, scale),
        x |> number(y, value, color, scale),
    }
}

// A menu volume slider: minus button, filled bar, plus button and percentage.
// Returns the adjusted value so the caller can store it back in the World.
pub fn draw_volume_row(app: &mut App, label: &str, value: i64, y: i64, color: u32) -> i64 {
    let {
        label_x: i64 = WIDTH - 258,
        minus_x: i64 = WIDTH - 208,
        slider_x: i64 = WIDTH - 176,
        plus_x: i64 = WIDTH - 88
    };
    app.{
        1 |> text_size(),
        label_x |> text(y + 8, label, 140 |> rgb(160, 200)),
    }
    let {
        box: i64 = 24,
        minus_hot: bool = app.hovered(minus_x, y, box, box),
        plus_hot: bool = app.hovered(plus_x, y, box, box)
    };
    app.{
        minus_x |> fill_rect(y, box, box, 18 |> rgb(26, 52)),
        minus_x |> rect(y, box, box, if minus_hot { color } else { rgb(70, 96, 150) }),
        minus_x + 12 |> text_centered(y + 8, "-", 236 |> rgb(248, 255)),
        plus_x |> fill_rect(y, box, box, 18 |> rgb(26, 52)),
        plus_x |> rect(y, box, box, if plus_hot { color } else { rgb(70, 96, 150) }),
        plus_x + 12 |> text_centered(y + 8, "+", 236 |> rgb(248, 255)),
        slider_x |> fill_rect(y + 8, 80, 8, 18 |> rgb(26, 52)),
        slider_x |> fill_rect(y + 8, value * 80 / 100, 8, color),
        WIDTH - 34 - (value |> number_width(1)) |> number(y + 8, value, 220 |> rgb(235, 250), 1),
        WIDTH - 32 |> text(y + 8, "%", 220 |> rgb(235, 250)),
    }
    var result: i64 = value;
    if minus_hot && app.input.clicked {
        result -= 5
    }
    if plus_hot && app.input.clicked {
        result += 5
    }
    result = if result < 0 { 0 } else { result };
    result = if result > 100 { 100 } else { result };
    result
}

pub fn draw_heart(app: &mut App, x: i64, y: i64, filled: bool) {
    var color: u32 = if filled { rgb(255, 80, 120) } else { rgb(64, 34, 52) };
    app.{
        x + 2 |> fill_rect(y, 3, 3, color),
        x + 8 |> fill_rect(y, 3, 3, color),
        x |> fill_rect(y + 3, 13, 4, color),
        x + 2 |> fill_rect(y + 7, 9, 3, color),
        x + 4 |> fill_rect(y + 10, 5, 2, color),
    }
}

// A lemniscate drawn as one flowing stroke: the path crosses at the centre,
// so the two loops read as a single infinity symbol instead of twin rings.
// The shape rides a Gerono lemniscate, tall enough to see at HUD size.
pub fn draw_infinity(app: &mut App, cx: i64, cy: i64, color: u32) {
    let steps: i64 = 36;
    var {prev_x: i64 = cx - 9, prev_y: i64 = cy, last: bool = false, seg: i64 = 0};
    while seg <= steps {
        let {
            t: f64 = 6.283185307179586 * seg as f64 / steps as f64,
            ct: f64 = t |> cos(),
            st: f64 = t |> sin()
        };
        var {nx: i64 = (cx as f64 + ct * 9.0) as i64, ny: i64 = cy};
        if seg < steps {
            ny = (cy as f64 + st * ct * 7.0) as i64
        } else {
            last = true
        }
        if seg > 0 {
            app.line(prev_x, prev_y, nx, ny, color);
        }
        prev_x = nx;
        prev_y = ny;
        seg += 1;
    }
    if last {
        ret
    }
}

pub fn draw_stat_icon(app: &mut App, icon: i64, cx: i64, cy: i64, color: u32) {
    if icon < 0 {
        ret
    }
    match icon {
        0 => {
            // Damage: an eight-ray burst.
            app.{
                cx |> line(cy - 5, cx, cy + 5, color),
                cx - 5 |> line(cy, cx + 5, cy, color),
                cx - 3 |> line(cy - 3, cx + 3, cy + 3, color),
                cx - 3 |> line(cy + 3, cx + 3, cy - 3, color),
            }
        },
        1 => {
            // Bullet speed: a double chevron.
            app.{
                cx - 4 |> line(cy - 4, cx + 1, cy, color),
                cx + 1 |> line(cy, cx - 4, cy + 4, color),
                cx + 1 |> line(cy - 4, cx + 6, cy, color),
                cx + 6 |> line(cy, cx + 1, cy + 4, color),
            }
        },
        2 => {
            // Movement: three trailing streaks.
            app.{
                cx - 5 |> line(cy - 4, cx + 4, cy - 4, color),
                cx - 5 |> line(cy, cx + 5, cy, color),
                cx - 5 |> line(cy + 4, cx + 4, cy + 4, color),
            }
        },
        3 => {
            // Bullet size: a ring with a core.
            app.{
                cx + 1 |> circle(cy, 4, color),
                cx |> fill_rect(cy - 1, 2, 2, color),
            }
        },
        4 => {
            // Sonar: two rings.
            app.{
                cx |> circle(cy, 5, color),
                cx |> circle(cy, 2, color),
            }
        },
        5 => {
            // Magazine: a boxed stack of rounds.
            app.{
                cx - 4 |> rect(cy - 5, 8, 10, color),
                cx - 2 |> fill_rect(cy - 3, 4, 2, color),
                cx - 2 |> fill_rect(cy + 1, 4, 2, color),
            }
        },
        6 => {
            // Invulnerability: a shield with a cross.
            app.{
                cx - 4 |> line(cy - 5, cx + 4, cy - 5, color),
                cx - 4 |> line(cy - 5, cx - 4, cy + 1, color),
                cx + 4 |> line(cy - 5, cx + 4, cy + 1, color),
                cx - 4 |> line(cy + 1, cx, cy + 5, color),
                cx + 4 |> line(cy + 1, cx, cy + 5, color),
                cx |> line(cy - 4, cx, cy + 2, color),
                cx - 3 |> line(cy - 1, cx + 3, cy - 1, color),
            }
        },
        _ => {
            // Range: a double-ended arrow across the cell.
            app.{
                cx - 5 |> line(cy, cx + 5, cy, color),
                cx - 5 |> line(cy - 3, cx - 1, cy, color),
                cx - 5 |> line(cy + 3, cx - 1, cy, color),
                cx + 5 |> line(cy - 3, cx + 1, cy, color),
                cx + 5 |> line(cy + 3, cx + 1, cy, color),
            }
        },
    }
}

pub fn draw_stat(app: &mut App, cx: i64, y: i64, label: &str, value: i64) {
    app.{
        1 |> text_size(),
        cx |> text_centered(y, label, 115 |> rgb(135, 175)),
        cx - (value |> number_width(2)) / 2 |> number(y + 11, value, 235 |> rgb(245, 255), 2),
    }
}

pub fn draw_stat_secs(app: &mut App, cx: i64, y: i64, label: &str, tenths: i64) {
    app.{
        1 |> text_size(),
        cx |> text_centered(y, label, 115 |> rgb(135, 175)),
    }
    // Seconds and tenths stay single digits, so the slot keeps a fixed width.
    app.{
        cx - 14 |> number(y + 11, tenths / 10, 235 |> rgb(245, 255), 2),
        cx - 2 |> fill_rect(y + 22, 3, 3, 235 |> rgb(245, 255)),
        cx + 3 |> number(y + 11, tenths % 10, 235 |> rgb(245, 255), 2),
    }
}

// The icon sits just left of a stat label, sharing its row.
pub fn draw_stat_badge(app: &mut App, icon: i64, cx: i64, y: i64) {
    app |> draw_stat_icon(icon, cx - 24, y + 4, 120 |> rgb(190, 220));
}

pub fn draw_refresh_icon(app: &mut App, cx: i64, cy: i64, color: u32) {
    let {start: f64 = 0.78, sweep: f64 = 5.0, steps: i64 = 22, outer: f64 = 9.0, inner: f64 = 6.5};
    var seg: i64 = 0;
    while seg < steps {
        let {
            a1: f64 = start + sweep * seg as f64 / steps as f64,
            a2: f64 = start + sweep * (seg + 1) as f64 / steps as f64
        };
        app.line((cx as f64 + cos(a1) * outer) as i64,
            (cy as f64 + sin(a1) * outer) as i64,
            (cx as f64 + cos(a2) * outer) as i64,
            (cy as f64 + sin(a2) * outer) as i64,
            color);
        app.line((cx as f64 + cos(a1) * inner) as i64,
            (cy as f64 + sin(a1) * inner) as i64,
            (cx as f64 + cos(a2) * inner) as i64,
            (cy as f64 + sin(a2) * inner) as i64,
            color);
        seg += 1;
    }
    // Head on the trailing end of the sweep, pointing around the arc.
    let {
        end: f64 = start + sweep,
        ex: f64 = cx as f64 + (end |> cos()) * 9.0,
        ey: f64 = cy as f64 + (end |> sin()) * 9.0,
        tangent_x: f64 = -sin(end),
        tangent_y: f64 = end |> cos(),
        tip_x: i64 = (ex + tangent_x * 6.0) as i64,
        tip_y: i64 = (ey + tangent_y * 6.0) as i64,
        base_x: f64 = ex - tangent_x * 2.0,
        base_y: f64 = ey - tangent_y * 2.0,
        bx1: i64 = (base_x - cos(end) * 4.5) as i64,
        by1: i64 = (base_y - sin(end) * 4.5) as i64,
        bx2: i64 = (base_x + cos(end) * 4.5) as i64,
        by2: i64 = (base_y + sin(end) * 4.5) as i64
    };
    var fill: i64 = 0;
    while fill < 7 {
        let t: f64 = fill as f64 / 6.0;
        app.line(tip_x,
            tip_y,
            (bx1 as f64 + (bx2 - bx1) as f64 * t) as i64,
            (by1 as f64 + (by2 - by1) as f64 * t) as i64,
            color);
        fill += 1;
    }
}

// One rarity column in the card codex.
