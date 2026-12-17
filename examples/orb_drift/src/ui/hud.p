// The in-run heads-up display: hearts, sonar, live stats and weapon cells.

use std::{gfx::{mix, rgb}, math::clamp_f64};

use game::{App, number_width};

use orb_drift::{
    core::{
        HEIGHT,
        WIDTH,
        ammo_is_infinite,
        gun_stats,
        invulnerable_time,
        PLAYER_SPEED,
        sonar_cooldown_for,
        weapon_stats,
        WeaponStats,
        World,
    },
    framework::ui::{
        draw_heart,
        draw_infinity,
        draw_stat,
        draw_stat_badge,
        draw_stat_secs,
    },
};

pub fn draw_weapon_box(app: &mut App, w: &World, x: i64, slot: i64) {
    let {
        y: i64 = 8,
        width: i64 = 96,
        height: i64 = 44,
        stats: WeaponStats = slot |> weapon_stats(),
        selected: bool = w.weapon == slot
    };
    var {face: u32 = 12 |> rgb(16, 34), edge: u32 = 38 |> rgb(48, 78)};
    if selected {
        face = stats.color |> mix(4 |> rgb(6, 16), 0.72);
        edge = stats.color;
    }
    app.{
        x |> fill_rect(y, width, height, face),
        x |> rect(y, width, height, edge),
        x + 8 |> number(y + 7, slot + 1, 150 |> rgb(165, 200), 2),
        x + 46 |> fill_circle(y + 16, 3, stats.color),
        x + 43 |> fill_rect(y + 16, 6, 12, stats.color),
        x + 43 |> fill_rect(y + 28, 6, 3, stats.color |> mix(0 |> rgb(0, 0), 0.45)),
    }
    // Current rounds over the magazine capacity, then the reserve below.
    let {
        capacity: i64 = w.mag_size[slot],
        mag: i64 = w.mag[slot],
        right: i64 = x + width - 8,
        capacity_width: i64 = capacity |> number_width(1),
        mag_color: u32 = if mag == 0 { rgb(255, 90, 100) } else { rgb(255, 255, 255) }
    };
    app.{
        right - capacity_width |> number(y + 12, capacity, 150 |> rgb(165, 200), 1),
        1 |> text_size(),
        right - capacity_width - 6 |> text(y + 12, "/", 150 |> rgb(165, 200)),
        right - capacity_width - 10 - (mag |> number_width(2)) |> number(y + 6, mag, mag_color, 2),
    }
    if slot |> ammo_is_infinite() {
        app |> draw_infinity(right - 12, y + 34, 150 |> rgb(220, 255));
    } else {
        let {
            reserve: i64 = w.reserve[slot],
            reserve_color: u32 = if reserve > 0 { rgb(220, 235, 250) } else { rgb(150, 165, 200) }
        };
        app.number(right - number_width(reserve, 1), y + 34, reserve, reserve_color, 1);
    }
}

pub fn draw_hud_top(app: &mut App, w: &World) {
    // Top-left stack: lives and coins, then level, then sonar, then stats.
    var heart_slot: i64 = 0;
    while heart_slot < w.max_lives {
        app |> draw_heart(20 + heart_slot * 17, 16, heart_slot < w.lives);
        heart_slot += 1;
    }
    let coin_x: i64 = 30 + w.max_lives * 17;
    app.{
        coin_x |> fill_circle(22, 6, 255 |> rgb(190, 60)),
        coin_x |> fill_circle(22, 3, 255 |> rgb(242, 170)),
        coin_x + 11 |> number(13, w.coins, 255 |> rgb(232, 150), 2),
    }

    app.{
        2 |> text_size(),
        20 |> text(37, "LVL", 140 |> rgb(205, 165)),
        57 |> number(37, w.level, 215 |> rgb(255, 225), 2),
        94 |> fill_rect(44, 102, 7, 18 |> rgb(32, 26)),
    }
    var xp_fill: i64 = if w.xp_next > 0 { 102 * w.xp / w.xp_next } else { 0 };
    xp_fill = if xp_fill > 102 { 102 } else { xp_fill };
    app.{
        94 |> fill_rect(44, xp_fill, 7, 126 |> rgb(236, 168)),
        94 |> rect(44, 102, 7, 60 |> rgb(110, 86)),
    }

    let cooldown: f64 = w |> sonar_cooldown_for();
    app.{
        1 |> text_size(),
        20 |> text(62, "SONAR", 110 |> rgb(170, 200)),
        74 |> fill_rect(65, 100, 7, 18 |> rgb(28, 42)),
    }
    let ratio: f64 = if cooldown > 0.0 { clamp_f64(1.0 - w.cooldown / cooldown, 0.0, 1.0) } else { 0.0 };
    app.fill_rect(74, 65, (100.0 * ratio) as i64, 7, rgb(90, 220, 255));
    if w.cooldown > 0.0 {
        app.{
            184 |> number(62, (w.cooldown + 0.999) as i64, 150 |> rgb(220, 240), 1),
            194 |> text(62, "s", 150 |> rgb(220, 240)),
        }
    } else {
        app.text(184, 62, "READY", rgb(130, 255, 190));
    }

    // Live upgrade readout starts below the sonar line.
    let gun: WeaponStats = w |> gun_stats(w.weapon);
    app |> draw_stat_badge(0, 44, 92);
    app |> draw_stat(44, 92, "DMG", gun.damage);
    app |> draw_stat_badge(1, 104, 92);
    app |> draw_stat(104, 92, "BSPD", gun.speed as i64);
    app |> draw_stat_badge(2, 164, 92);
    app |> draw_stat(164, 92, "MOVE", (PLAYER_SPEED + w.move_bonus) as i64);
    app |> draw_stat_badge(3, 224, 92);
    app |> draw_stat(224, 92, "SIZE", gun.radius);
    app |> draw_stat_badge(4, 44, 130);
    app |> draw_stat(44, 130, "SONAR", (cooldown + 0.5) as i64);
    app |> draw_stat_badge(5, 104, 130);
    app |> draw_stat(104, 130, "MAG", w.mag_size[w.weapon]);
    app |> draw_stat_badge(6, 164, 130);
    app |> draw_stat_secs(164, 130, "INVUL", (invulnerable_time(w) * 10.0) as i64);
    app |> draw_stat_badge(7, 224, 130);
    app |> draw_stat(224, 130, "RNG", gun.range as i64);
}

pub fn draw_hud_slots(app: &mut App, w: &World) {
    let boxes_x: i64 = WIDTH / 2 - 152;
    app |> draw_weapon_box(w, boxes_x, 0);
    app |> draw_weapon_box(w, boxes_x + 104, 1);
    app |> draw_weapon_box(w, boxes_x + 208, 2);
    // FPS stays pinned in the bottom-left corner.
    app.{
        16 |> text(HEIGHT - 20, "FPS", 110 |> rgb(130, 165)),
        46 |> number(HEIGHT - 20, w.fps_smooth as i64, 180 |> rgb(210, 230), 1),
    }
    // Time and best close the HUD in the bottom-right corner.
    app |> draw_stat(WIDTH - 145, HEIGHT - 50, "TIME", w.survived as i64);
    app |> draw_stat(WIDTH - 55, HEIGHT - 50, "BEST", w.best as i64);
}
