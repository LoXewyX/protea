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
        stats: WeaponStats = weapon_stats(slot),
        selected: bool = w.weapon == slot
    };
    var {face: u32 = rgb(12, 16, 34), edge: u32 = rgb(38, 48, 78)};
    if selected {
        face = mix(stats.color, rgb(4, 6, 16), 0.72);
        edge = stats.color;
    }
    app.{
        fill_rect(x, y, width, height, face),
        rect(x, y, width, height, edge),
        number(x + 8, y + 7, slot + 1, rgb(150, 165, 200), 2),
        fill_circle(x + 46, y + 16, 3, stats.color),
        fill_rect(x + 43, y + 16, 6, 12, stats.color),
        fill_rect(x + 43, y + 28, 6, 3, mix(stats.color, rgb(0, 0, 0), 0.45)),
    }
    // Current rounds over the magazine capacity, then the reserve below.
    let {
        capacity: i64 = w.mag_size[slot],
        mag: i64 = w.mag[slot],
        right: i64 = x + width - 8,
        capacity_width: i64 = number_width(capacity, 1),
        mag_color: u32 = if mag == 0 { rgb(255, 90, 100) } else { rgb(255, 255, 255) }
    };
    app.{
        number(right - capacity_width, y + 12, capacity, rgb(150, 165, 200), 1),
        text_size(1),
        text(right - capacity_width - 6, y + 12, "/", rgb(150, 165, 200)),
        number(right - capacity_width - 10 - (number_width(mag, 2)), y + 6, mag, mag_color, 2),
    }
    if ammo_is_infinite(slot) {
        draw_infinity(app, right - 12, y + 34, rgb(150, 220, 255));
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
        draw_heart(app, 20 + heart_slot * 17, 16, heart_slot < w.lives);
        heart_slot += 1;
    }
    let coin_x: i64 = 30 + w.max_lives * 17;
    app.{
        fill_circle(coin_x, 22, 6, rgb(255, 190, 60)),
        fill_circle(coin_x, 22, 3, rgb(255, 242, 170)),
        number(coin_x + 11, 13, w.coins, rgb(255, 232, 150), 2),
    }

    app.{
        text_size(2),
        text(20, 37, "LVL", rgb(140, 205, 165)),
        number(57, 37, w.level, rgb(215, 255, 225), 2),
        fill_rect(94, 44, 102, 7, rgb(18, 32, 26)),
    }
    var xp_fill: i64 = if w.xp_next > 0 { 102 * w.xp / w.xp_next } else { 0 };
    xp_fill = if xp_fill > 102 { 102 } else { xp_fill };
    app.{
        fill_rect(94, 44, xp_fill, 7, rgb(126, 236, 168)),
        rect(94, 44, 102, 7, rgb(60, 110, 86)),
    }

    let cooldown: f64 = sonar_cooldown_for(w);
    app.{
        text_size(1),
        text(20, 62, "SONAR", rgb(110, 170, 200)),
        fill_rect(74, 65, 100, 7, rgb(18, 28, 42)),
    }
    let ratio: f64 = if cooldown > 0.0 { clamp_f64(1.0 - w.cooldown / cooldown, 0.0, 1.0) } else { 0.0 };
    app.fill_rect(74, 65, (100.0 * ratio) as i64, 7, rgb(90, 220, 255));
    if w.cooldown > 0.0 {
        app.{
            number(184, 62, (w.cooldown + 0.999) as i64, rgb(150, 220, 240), 1),
            text(194, 62, "s", rgb(150, 220, 240)),
        }
    } else {
        app.text(184, 62, "READY", rgb(130, 255, 190));
    }

    // Live upgrade readout starts below the sonar line.
    let gun: WeaponStats = gun_stats(w, w.weapon);
    draw_stat_badge(app, 0, 44, 92);
    draw_stat(app, 44, 92, "DMG", gun.damage);
    draw_stat_badge(app, 1, 104, 92);
    draw_stat(app, 104, 92, "BSPD", gun.speed as i64);
    draw_stat_badge(app, 2, 164, 92);
    draw_stat(app, 164, 92, "MOVE", (PLAYER_SPEED + w.move_bonus) as i64);
    draw_stat_badge(app, 3, 224, 92);
    draw_stat(app, 224, 92, "SIZE", gun.radius);
    draw_stat_badge(app, 4, 44, 130);
    draw_stat(app, 44, 130, "SONAR", (cooldown + 0.5) as i64);
    draw_stat_badge(app, 5, 104, 130);
    draw_stat(app, 104, 130, "MAG", w.mag_size[w.weapon]);
    draw_stat_badge(app, 6, 164, 130);
    draw_stat_secs(app, 164, 130, "INVUL", (invulnerable_time(w) * 10.0) as i64);
    draw_stat_badge(app, 7, 224, 130);
    draw_stat(app, 224, 130, "RNG", gun.range as i64);
}

pub fn draw_hud_slots(app: &mut App, w: &World) {
    let boxes_x: i64 = WIDTH / 2 - 152;
    draw_weapon_box(app, w, boxes_x, 0);
    draw_weapon_box(app, w, boxes_x + 104, 1);
    draw_weapon_box(app, w, boxes_x + 208, 2);
    // FPS stays pinned in the bottom-left corner.
    app.{
        text(16, HEIGHT - 20, "FPS", rgb(110, 130, 165)),
        number(46, HEIGHT - 20, w.fps_smooth as i64, rgb(180, 210, 230), 1),
    }
    // Time and best close the HUD in the bottom-right corner.
    draw_stat(app, WIDTH - 145, HEIGHT - 50, "TIME", w.survived as i64);
    draw_stat(app, WIDTH - 55, HEIGHT - 50, "BEST", w.best as i64);
}
