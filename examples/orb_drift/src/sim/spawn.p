// Enemy roster placement and wave composition. Pure setup, no drawing.

use std::{gfx::rgb, math::{clamp_f64, cos, sin, sqrt}, random};

use game::App;

use orb_drift::{
    core::{
        BOSS_WAVE,
        ENEMY_COUNT,
        enemy_health_for,
        free_enemy_slot,
        free_slot,
        HEIGHT,
        KIND_BOSS,
        KIND_CROSS,
        KIND_PACK,
        KIND_SPAWNER,
        KIND_WISP,
        PARTICLE_COUNT,
        rand_float,
        wave_count,
        wave_enemy_kind,
        WIDTH,
        World,
    },
    framework::audio,
};

// The player arrives through a door, so the first wave keeps this much room
// around the entry point before an enemy can reach them.
const SPAWN_CLEARANCE: f64 = 250.0;

pub fn spawn_x_for(slot: i64) -> i64 {
    match slot {
        0 => 110,
        1 => WIDTH - 110,
        2 => WIDTH / 2,
        3 => 150,
        4 => WIDTH - 150,
        5 => WIDTH / 2,
        6 => 110,
        7 => WIDTH - 110,
        8 => WIDTH / 2 - 240,
        9 => WIDTH / 2 + 240,
        10 => 180,
        11 => WIDTH - 180,
        12 => WIDTH / 2 - 60,
        13 => WIDTH / 2 + 60,
        14 => 90,
        _ => WIDTH - 90,
    }
}

pub fn spawn_y_for(slot: i64) -> i64 {
    match slot {
        0 => 170,
        1 => 190,
        2 => 130,
        3 => 490,
        4 => 490,
        5 => 310,
        6 => 360,
        7 => 360,
        8 => 250,
        9 => 250,
        10 => 410,
        11 => 410,
        12 => 170,
        13 => 170,
        14 => 270,
        _ => 270,
    }
}

pub fn init_enemy(w: &mut World, slot: i64, kind: i64, x: f64, y: f64) {
    w.enemy_kind[slot] = kind;
    w.enemy_health[slot] = enemy_health_for(kind, w.wave);
    w.enemy_max[slot] = w.enemy_health[slot];
    w.enemy_flash[slot] = 0.0;
    w.enemy_stun[slot] = 0.0;
    w.enemy_charge[slot] = 0.0;
    w.enemy_shock_jumped[slot] = false;
    w.enemy_push_life[slot] = 0.0;
    w.enemy_minion[slot] = false;
    w.enemy_fire[slot] = 1.2 + rand_float(&mut w.rng, 90) / 100.0;
    w.enemy_beam_charge[slot] = 0.0;
    w.enemy_beam_life[slot] = 0.0;
    w.enemy_beam_y[slot] = y;
    w.enemy_warp_timer[slot] = 0.0;
    w.enemy_warp_x[slot] = x;
    w.enemy_warp_y[slot] = y;
    w.enemy_x[slot] = clamp_f64(x, 30.0, (WIDTH - 30) as f64);
    w.enemy_y[slot] = clamp_f64(y, 40.0, (HEIGHT - 40) as f64);
    w.enemy_alive[slot] = true;
}

pub fn fire_enemy_bullet(w: &mut World, x: f64, y: f64, vx: f64, vy: f64, life: f64) {
    let shot: i64 = free_slot(&w.eb_life);
    if shot >= 0 {
        w.eb_x[shot] = x;
        w.eb_y[shot] = y;
        w.eb_vx[shot] = vx;
        w.eb_vy[shot] = vy;
        w.eb_life[shot] = life;
        w.eb_bounce[shot] = 0;
    }
}

// The mage's arrival burst: three bolts in a narrow fan plus a small flash.
pub fn mage_cast(w: &mut World, app: &mut App, index: i64) {
    let {
        bolt_dx: f64 = w.player_x - w.enemy_x[index],
        bolt_dy: f64 = w.player_y - w.enemy_y[index],
        bolt_len: f64 = sqrt(bolt_dx * bolt_dx + bolt_dy * bolt_dy)
    };
    if bolt_len > 0.001 {
        let {
            bolt_nx: f64 = bolt_dx / bolt_len,
            bolt_ny: f64 = bolt_dy / bolt_len,
            bolt_cs: f64 = cos(0.2),
            bolt_sn: f64 = sin(0.2),
            bolt_speed: f64 = 190.0
        };
        fire_enemy_bullet(w,
            w.enemy_x[index],
            w.enemy_y[index],
            (bolt_nx * bolt_cs - bolt_ny * bolt_sn) * bolt_speed,
            (bolt_nx * bolt_sn + bolt_ny * bolt_cs) * bolt_speed,
            4.0);
        fire_enemy_bullet(w,
            w.enemy_x[index],
            w.enemy_y[index],
            bolt_nx * bolt_speed,
            bolt_ny * bolt_speed,
            4.0);
        fire_enemy_bullet(w,
            w.enemy_x[index],
            w.enemy_y[index],
            (bolt_nx * bolt_cs + bolt_ny * bolt_sn) * bolt_speed,
            (-bolt_nx * bolt_sn + bolt_ny * bolt_cs) * bolt_speed,
            4.0);
    }
    var spark: i64 = 0;
    while spark < 5 {
        let {
            spark_slot: i64 = (index * 5 + spark) % PARTICLE_COUNT,
            spark_angle: f64 = 6.283185307179586 * spark as f64 / 5.0
        };
        w.particle_x[spark_slot] = w.enemy_x[index];
        w.particle_y[spark_slot] = w.enemy_y[index];
        w.particle_vx[spark_slot] = cos(spark_angle) * 120.0;
        w.particle_vy[spark_slot] = sin(spark_angle) * 120.0;
        w.particle_life[spark_slot] = 0.35;
        w.particle_tint[spark_slot] = rgb(200, 140, 255);
        spark += 1;
    }
    audio::sfx(app, audio::MAGE_CAST);
}

pub fn spawn_wave(w: &mut World, app: &mut App) {
    let count: i64 = wave_count(w.wave);
    var clear_slot: i64 = 0;
    while clear_slot < ENEMY_COUNT {
        w.enemy_alive[clear_slot] = false;
        clear_slot += 1;
    }
    var {spawn_slot: i64 = 0, spawners_here: i64 = 0};
    while spawn_slot < count {
        w.enemy_kind[spawn_slot] = wave_enemy_kind(w.wave, spawn_slot);
        // The harasser is optional: only some rooms roll one.
        let harasser_wave: bool = w.wave >= 3 && w.wave < BOSS_WAVE;
        if harasser_wave {
            let odd_roll: i64 = random::next_range(&mut w.rng, 100);
            w.enemy_kind[spawn_slot] = if odd_roll < 10 { KIND_WISP } else { w.enemy_kind[spawn_slot] };
        }
        // A summoner in an already crowded room snowballs into a wall of
        // minions, so keep at most one and only among the first few slots.
        let {
            spawner_here: bool = w.enemy_kind[spawn_slot] == KIND_SPAWNER,
            spawner_crowded: bool = spawn_slot >= 7 || spawners_here >= 1
        };
        if spawner_here && spawner_crowded {
            w.enemy_kind[spawn_slot] = KIND_CROSS
        }
        if spawner_here && !spawner_crowded {
            spawners_here += 1
        }
        w.enemy_health[spawn_slot] = enemy_health_for(w.enemy_kind[spawn_slot], w.wave);
        w.enemy_max[spawn_slot] = w.enemy_health[spawn_slot];
        w.enemy_flash[spawn_slot] = 0.0;
        w.enemy_stun[spawn_slot] = 0.0;
        w.enemy_charge[spawn_slot] = 0.0;
        w.enemy_shock_jumped[spawn_slot] = false;
        w.enemy_push_life[spawn_slot] = 0.0;
        w.enemy_minion[spawn_slot] = false;
        w.enemy_beam_charge[spawn_slot] = 0.0;
        w.enemy_beam_life[spawn_slot] = 0.0;
        w.enemy_beam_y[spawn_slot] = 0.0;
        w.enemy_warp_timer[spawn_slot] = 0.0;
        w.enemy_warp_x[spawn_slot] = 0.0;
        w.enemy_warp_y[spawn_slot] = 0.0;
        w.enemy_fire[spawn_slot] = 1.2 + rand_float(&mut w.rng, 90) / 100.0;
        w.enemy_alive[spawn_slot] = true;
        if w.enemy_kind[spawn_slot] == KIND_BOSS {
            w.enemy_x[spawn_slot] = (WIDTH / 2) as f64;
            w.enemy_y[spawn_slot] = 120.0;
            // Hold the side opposite the door the player came through.
            if w.entry_dx > 0 {
                w.enemy_x[spawn_slot] = (WIDTH - 130) as f64;
                w.enemy_y[spawn_slot] = (HEIGHT / 2) as f64;
            } else if w.entry_dx < 0 {
                w.enemy_x[spawn_slot] = 130.0;
                w.enemy_y[spawn_slot] = (HEIGHT / 2) as f64;
            } else if w.entry_dy > 0 {
                w.enemy_x[spawn_slot] = (WIDTH / 2) as f64;
                w.enemy_y[spawn_slot] = (HEIGHT - 130) as f64;
            } else if w.entry_dy < 0 {
                w.enemy_x[spawn_slot] = (WIDTH / 2) as f64;
                w.enemy_y[spawn_slot] = 130.0;
            }
            w.boss_slot = spawn_slot;
        } else {
            w.enemy_x[spawn_slot] = spawn_x_for(spawn_slot) as f64;
            w.enemy_x[spawn_slot] += (random::next_range(&mut w.rng, 41) - 20) as f64;
            w.enemy_y[spawn_slot] = spawn_y_for(spawn_slot) as f64;
            w.enemy_y[spawn_slot] += (random::next_range(&mut w.rng, 41) - 20) as f64;
            // Never spawn on top of the player: push the point out to a safe
            // ring. If a wall eats that push, mirror it to the far side.
            let {
                spawn_dx: f64 = w.enemy_x[spawn_slot] - w.player_x,
                spawn_dy: f64 = w.enemy_y[spawn_slot] - w.player_y,
                spawn_away: f64 = sqrt(spawn_dx * spawn_dx + spawn_dy * spawn_dy)
            };
            if spawn_away < SPAWN_CLEARANCE {
                if spawn_away < 0.001 {
                    w.enemy_x[spawn_slot] = w.player_x + SPAWN_CLEARANCE;
                    w.enemy_y[spawn_slot] = w.player_y;
                } else {
                    w.enemy_x[spawn_slot] = w.player_x + spawn_dx / spawn_away * SPAWN_CLEARANCE;
                    w.enemy_y[spawn_slot] = w.player_y + spawn_dy / spawn_away * SPAWN_CLEARANCE;
                }
                w.enemy_x[spawn_slot] = clamp_f64(w.enemy_x[spawn_slot], 34.0, (WIDTH - 34) as f64);
                w.enemy_y[spawn_slot] = clamp_f64(w.enemy_y[spawn_slot],
                    34.0,
                    (HEIGHT - 34) as f64);
                let {
                    mirror_dx: f64 = w.enemy_x[spawn_slot] - w.player_x,
                    mirror_dy: f64 = w.enemy_y[spawn_slot] - w.player_y,
                    mirror_close: bool = mirror_dx * mirror_dx + mirror_dy * mirror_dy < 150.0 * 150.0
                };
                if mirror_close {
                    w.enemy_x[spawn_slot] = clamp_f64(w.player_x - mirror_dx,
                        34.0,
                        (WIDTH - 34) as f64);
                    w.enemy_y[spawn_slot] = clamp_f64(w.player_y - mirror_dy,
                        34.0,
                        (HEIGHT - 34) as f64);
                }
            }
        }
        spawn_slot += 1;
    }
    // A pack runner arrives with two friends, so it reads as a group.
    var pack_probe: i64 = 0;
    while pack_probe < count {
        let {
            pack_here: bool = w.enemy_alive[pack_probe] && w.enemy_kind[pack_probe] == KIND_PACK,
            friends_needed: i64 = if pack_here { 2 } else { 0 }
        };
        var friend: i64 = 0;
        while friend < friends_needed {
            let friend_slot: i64 = free_enemy_slot(&w.enemy_alive);
            if friend_slot >= 0 {
                init_enemy(w,
                    friend_slot,
                    KIND_PACK,
                    w.enemy_x[pack_probe] + 18.0 - 36.0 * friend as f64,
                    w.enemy_y[pack_probe] + 22.0);
            }
            friend += 1;
        }
        pack_probe += 1;
    }
    audio::sfx(app, audio::WAVE_START);
}
