// Round bookkeeping: survival, clearing waves, pickups and loot summary.

use std::{gfx::rgb, math::{cos, sin, sqrt}};

use game::{App, SCENE_OVER};

use orb_drift::{
    core::{
        clear_hazards,
        collect_ammo,
        ENEMY_COUNT,
        MAGNET_RANGE,
        MAGNET_SPEED,
        MAP_SIZE,
        ORB_COUNT,
        orb_stats,
        OrbStats,
        PARTICLE_COUNT,
        ROOM_BOSS,
        World,
    },
    framework::audio,
    sim::session::{
        current_room_type,
        start_run,
    },
};

pub fn update_round(w: &mut World, app: &mut App) {
    var {alive_count: i64 = 0, count_index: i64 = 0};
    while count_index < ENEMY_COUNT {
        if w.enemy_alive[count_index] {
            alive_count += 1
        }
        count_index += 1;
    }
    if w.lives <= 0 {
        w |> start_run(app);
        app |> audio::sfx(audio::GAME_OVER);
        ret;
    }
    if w.wave_active && alive_count == 0 {
        w.wave_active = false;
        let room_index: i64 = w.room_y * MAP_SIZE + w.room_x;
        w.map_cleared[room_index] = true;
        w |> clear_hazards();
        let boss_room: bool = w |> current_room_type() == ROOM_BOSS;
        if boss_room {
            w.over_reason = 1;
            app.go_to(SCENE_OVER);
            ret;
        }
        // Clearing a room only opens the doors; loot comes from kills.
        app |> audio::sfx(audio::ROOM_CLEAR);
    }

    // A heart is only spent when it can heal; at full health it stays on the
    // floor instead of being destroyed for nothing.
    let {heart_dx: f64 = w.player_x - w.heart_x, heart_dy: f64 = w.player_y - w.heart_y};
    if w.heart_active && w.lives < w.max_lives && heart_dx * heart_dx + heart_dy * heart_dy < 24.0 * 24.0 {
        w.heart_active = false;
        w.lives += 1;
        app |> audio::sfx(audio::HEART_HEAL);
    }

    // Magnet Coil: ammo and the heart drift toward the player in range.
    let pull_step: f64 = MAGNET_SPEED * app.dt;
    var pull_index: i64 = 0;
    while pull_index < ORB_COUNT {
        let {
            pull_dx: f64 = w.player_x - w.orb_x[pull_index],
            pull_dy: f64 = w.player_y - w.orb_y[pull_index],
            pull_distance: f64 = pull_dx * pull_dx + pull_dy * pull_dy |> sqrt()
        };
        if w.magnet && w.orb_life[pull_index] > 0.0 && pull_distance > 1.0 && pull_distance < MAGNET_RANGE && pull_step < pull_distance {
            w.orb_x[pull_index] += pull_dx / pull_distance * pull_step;
            w.orb_y[pull_index] += pull_dy / pull_distance * pull_step;
        }
        pull_index += 1;
    }
    var coin_pull: i64 = 0;
    while coin_pull < ORB_COUNT {
        let {
            coin_dx: f64 = w.player_x - w.coin_x[coin_pull],
            coin_dy: f64 = w.player_y - w.coin_y[coin_pull],
            coin_distance: f64 = coin_dx * coin_dx + coin_dy * coin_dy |> sqrt()
        };
        if w.magnet && w.coin_on[coin_pull] && coin_distance > 1.0 && coin_distance < MAGNET_RANGE && pull_step < coin_distance {
            w.coin_x[coin_pull] += coin_dx / coin_distance * pull_step;
            w.coin_y[coin_pull] += coin_dy / coin_distance * pull_step;
        }
        coin_pull += 1;
    }
    // A heart at full health is left alone, so the magnet does not drag
    // it around (or waste it).
    let {
        heart_pull_dx: f64 = w.player_x - w.heart_x,
        heart_pull_dy: f64 = w.player_y - w.heart_y,
        heart_pull_distance: f64 = heart_pull_dx * heart_pull_dx + heart_pull_dy * heart_pull_dy |> sqrt()
    };
    if w.magnet && w.heart_active && w.lives < w.max_lives && heart_pull_distance > 1.0 && heart_pull_distance < MAGNET_RANGE && pull_step < heart_pull_distance {
        w.heart_x += heart_pull_dx / heart_pull_distance * pull_step;
        w.heart_y += heart_pull_dy / heart_pull_distance * pull_step;
    }

    // Coins are collected on touch; the magnet card also pulls them in.
    var coin_pickup: i64 = 0;
    while coin_pickup < ORB_COUNT {
        let {
            coin_pick_dx: f64 = w.coin_x[coin_pickup] - w.player_x,
            coin_pick_dy: f64 = w.coin_y[coin_pickup] - w.player_y
        };
        if w.coin_on[coin_pickup] && coin_pick_dx * coin_pick_dx + coin_pick_dy * coin_pick_dy < 23.0 * 23.0 {
            w.coins += w.coin_amount[coin_pickup];
            w.coin_on[coin_pickup] = false;
            app |> audio::sfx(audio::COIN);
            var coin_spark: i64 = 0;
            while coin_spark < 5 {
                let {
                    coin_slot: i64 = (coin_pickup * 5 + coin_spark) % PARTICLE_COUNT,
                    coin_angle: f64 = 6.283185307179586 * coin_spark as f64 / 5.0
                };
                w.particle_x[coin_slot] = w.coin_x[coin_pickup];
                w.particle_y[coin_slot] = w.coin_y[coin_pickup];
                w.particle_vx[coin_slot] = (coin_angle |> cos()) * 120.0;
                w.particle_vy[coin_slot] = (coin_angle |> sin()) * 120.0;
                w.particle_life[coin_slot] = 0.45;
                w.particle_tint[coin_slot] = 255 |> rgb(210, 90);
                coin_spark += 1;
            }
        }
        coin_pickup += 1;
    }

    // Enemy ammo drops. They stay in the room until collected.
    w.hover_orb = -1;
    var collect_index: i64 = 0;
    while collect_index < ORB_COUNT {
        let {
            pickup_alive: bool = w.orb_life[collect_index] > 0.0,
            pickup_stats: OrbStats = w.orb_kind[collect_index] |> orb_stats(),
            collect_dx: f64 = w.orb_x[collect_index] - w.player_x,
            collect_dy: f64 = w.orb_y[collect_index] - w.player_y,
            collect_distance: f64 = collect_dx * collect_dx + collect_dy * collect_dy |> sqrt(),
            reach: f64 = 17.0 + pickup_stats.radius as f64
        };
        if pickup_alive && collect_distance < reach {
            let ammo_kind: i64 = pickup_stats.ammo_kind;
            // The light gun is endless; the others fill their magazine
            // first and keep the surplus in reserve.
            // Pass the drop index: release loses integer arguments after
            // the first one, so the callee reads kind and amount itself.
            w |> collect_ammo(collect_index);
            let pickup_frequency: f64 = 520.0 + (w.mag[ammo_kind] % 400) as f64;
            app |> audio::ammo_pickup(pickup_frequency);
            let {burst_x: f64 = w.orb_x[collect_index], burst_y: f64 = w.orb_y[collect_index]};
            w.orb_life[collect_index] = 0.0;
            var burst: i64 = 0;
            while burst < 6 {
                let {
                    burst_slot: i64 = (collect_index * 6 + burst) % PARTICLE_COUNT,
                    burst_angle: f64 = 6.283185307179586 * burst as f64 / 6.0
                };
                w.particle_x[burst_slot] = burst_x;
                w.particle_y[burst_slot] = burst_y;
                w.particle_vx[burst_slot] = (burst_angle |> cos()) * 130.0;
                w.particle_vy[burst_slot] = (burst_angle |> sin()) * 130.0;
                w.particle_life[burst_slot] = 0.5;
                w.particle_tint[burst_slot] = pickup_stats.color;
                burst += 1;
            }
        }
        let hover_now: bool = pickup_alive && collect_distance >= reach;
        if hover_now {
            let hover_size: i64 = pickup_stats.radius + 8;
            let hovered_pickup: bool = app.hovered(w.orb_x[collect_index] as i64 - hover_size,
                w.orb_y[collect_index] as i64 - hover_size,
                hover_size * 2,
                hover_size * 2);
            w.hover_orb = if hovered_pickup { collect_index } else { w.hover_orb };
        }
        collect_index += 1;
    }
    let hover_changed: bool = w.hover_orb >= 0 && w.hover_orb != w.menu_hot;
    if hover_changed {
        app |> audio::sfx(audio::ORB_HOVER);
        w.menu_hot = w.hover_orb;
    }
    if w.hover_orb < 0 {
        w.menu_hot = -2
    }

    var particle_step: i64 = 0;
    while particle_step < PARTICLE_COUNT {
        if w.particle_life[particle_step] > 0.0 {
            w.particle_life[particle_step] -= app.dt;
            w.particle_x[particle_step] += w.particle_vx[particle_step] * app.dt;
            w.particle_y[particle_step] += w.particle_vy[particle_step] * app.dt;
            w.particle_vx[particle_step] *= 0.96;
            w.particle_vy[particle_step] *= 0.96;
        }
        particle_step += 1;
    }
    var flash_step: i64 = 0;
    while flash_step < ENEMY_COUNT {
        if w.enemy_flash[flash_step] > 0.0 {
            w.enemy_flash[flash_step] -= app.dt
        }
        flash_step += 1;
    }
}

// Loot a seen room still holds: bit 1 heart, bit 2 medium ammo, bit 4 heavy.
// The current room reads the live drops; the others read their stashed slots.

// Loot a seen room still holds: bit 1 heart, bit 2 medium ammo, bit 4 heavy.
// The current room reads the live drops; the others read their stashed slots.
pub fn room_loot_bits(w: &World, mx: i64, my: i64) -> i64 {
    var {bits: i64 = 0, slot: i64 = 0};
    if mx == w.room_x && my == w.room_y {
        bits |= if w.heart_active { 1 } else { 0 };
        while slot < ORB_COUNT {
            if w.orb_life[slot] > 0.0 {
                bits |= match w.orb_kind[slot] {
                    1 => 2,
                    2 => 4,
                    _ => 0,
                };
            }
            slot += 1;
        }
        ret bits;
    }
    let room: i64 = my * MAP_SIZE + mx;
    bits |= if w.room_heart_on[room] { 1 } else { 0 };
    while slot < ORB_COUNT {
        let store: i64 = room * ORB_COUNT + slot;
        if w.room_orb_on[store] {
            bits |= match w.room_orb_kind[store] {
                1 => 2,
                2 => 4,
                _ => 0,
            };
        }
        slot += 1;
    }
    bits
}
