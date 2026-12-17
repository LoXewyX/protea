// Per-frame simulation: player, enemies, boss patterns, hazards, shots
// and the combat half of the round.

use std::{gfx::rgb, math::{clamp_f64, cos, sin, sqrt}, random};

use game::{
    ACTION_ACCEPT,
    ACTION_AKIMBO,
    ACTION_CANCEL,
    ACTION_DOWN,
    ACTION_FIRE_DOWN,
    ACTION_FIRE_LEFT,
    ACTION_FIRE_RIGHT,
    ACTION_FIRE_UP,
    ACTION_LEFT,
    ACTION_RETRY,
    ACTION_RIGHT,
    ACTION_UP,
    ACTION_USE,
    ACTION_WEAPON_1,
    ACTION_WEAPON_2,
    ACTION_WEAPON_3,
    App,
};

use orb_drift::{
    core::{
        BULLET_COUNT,
        card_rarity,
        complete_reload,
        drop_ammo,
        drop_coins,
        EBULLET_COUNT,
        ENEMY_COLOR,
        ENEMY_COUNT,
        enemy_health_for,
        enemy_keep_away,
        enemy_radius_for,
        enemy_speed_scale,
        free_enemy_slot,
        free_slot,
        gun_stats,
        HEIGHT,
        invulnerable_time,
        KIND_BEAM,
        KIND_BOSS,
        KIND_CHARGER,
        KIND_CROSS,
        KIND_MAGE,
        KIND_PACK,
        KIND_SHOOTER,
        KIND_SNIPER,
        KIND_SPAWNER,
        KIND_SPLITTER,
        KIND_SUICIDE,
        KIND_WISP,
        LASER_COUNT,
        LEVEL_XP_BASE,
        LEVEL_XP_STEP,
        MAP_SIZE,
        METEOR_COUNT,
        near_shop,
        PARTICLE_COUNT,
        player_muzzle,
        PLAYER_SPEED,
        PUSH_TIME,
        rand_float,
        RESET_HOLD_TIME,
        ROOM_ARTILLERY,
        ROOM_SHOP,
        ROOM_WALL,
        SHOCK_CHAIN_DAMAGE,
        SHOCK_CHARGE_TIME,
        SHOCK_RANGE,
        shop_table_rect,
        sonar_cooldown_for,
        SONAR_RADIUS,
        start_reload,
        SUICIDE_COLOR,
        WALL_COUNT,
        WALL_HEALTH,
        WALL_ORBIT,
        WALL_RADIUS,
        WeaponStats,
        WIDTH,
        World,
    },
    framework::audio,
    sim::cards::grant_card,
    sim::round::update_round,
    sim::session::{
        current_room_type,
        start_run,
        update_doors,
    },
    sim::shop::{
        roll_high_card,
        SHOP_LINES,
    },
    sim::spawn::{
        fire_enemy_bullet,
        init_enemy,
        mage_cast,
    },
};

const BLAST_RADIUS: f64 = 66.0;
// Each enemy a medium round pierces costs range and one fifth of the damage.
const PIERCE_LIFE_KEEP: f64 = 0.8;
// Homing only nudges a round toward a nearby enemy in front of it, so it
// assists aim instead of turning every shot into a guaranteed hit.
const {HOMING_RANGE: f64 = 260.0, HOMING_TURN: f64 = 0.10};

pub fn update_play(w: &mut World, app: &mut App) {
    // Escape pauses; the overlay below offers Continue and Exit.
    if app.just_pressed(ACTION_CANCEL) {
        if w.shop_active {
            w.shop_active = false
        } else {
            w.paused = !w.paused
        }
    }

    if w.card_active || w.shop_active || w.paused {
        // Any fire still held when a menu pops up stays ignored until the
        // button is let go: the click that opened the overlay, and the one
        // that closed it, must never turn into shots.
        if app.input.mouse_down || app.down() & (ACTION_FIRE_LEFT | ACTION_FIRE_RIGHT | ACTION_FIRE_UP | ACTION_FIRE_DOWN) != 0 {
            w.fire_hold = true
        }
        ret;
    }

    if w.room_transition > 0.0 {
        w.room_transition -= app.dt;
        if w.room_transition < 0.0 {
            w.room_transition = 0.0
        }
        ret;
    }

    if w.fire_hold && !app.input.mouse_down && app.down() & (ACTION_FIRE_LEFT | ACTION_FIRE_RIGHT | ACTION_FIRE_UP | ACTION_FIRE_DOWN) == 0 {
        w.fire_hold = false
    }

    if !w.paused && app.transition == 0.0 {
        // Hold R to reset. A short press still reloads the current weapon.
        let holding_reset: bool = app.down() & ACTION_RETRY != 0;
        if holding_reset {
            w.reset_hold += app.dt;
            if w.reset_hold >= RESET_HOLD_TIME {
                w.reset_hold = 0.0;
                w |> start_run(app);
                ret;
            }
        } else if w.reset_hold > 0.0 {
            w.reset_hold = 0.0
        }
        // The boss room freezes behind a GET READY card until it counts down.
        if !w.wave_active && w.wave_prep > 0.0 {
            w.wave_prep -= app.dt;
            if w.wave_prep <= 0.0 {
                w.wave_prep = 0.0;
                w.wave_active = true;
                audio::sfx(app, audio::WAVE_START);
            }
            ret;
        }
        w |> update_player(app);
        w |> update_enemies(app);
        w |> update_boss(app);
        w |> update_hazards(app);
        w |> update_combat(app);
        w |> update_shock(app);
        w |> update_round(app);
        w |> update_doors(app);
    }
}

pub fn update_player(w: &mut World, app: &mut App) {
    if app.dt > 0.0001 {
        let instant_fps: f64 = 1.0 / app.dt;
        w.fps_smooth += (instant_fps - w.fps_smooth) * 0.12;
    }
    w.survived += app.dt;
    if w.cooldown > 0.0 {
        w.cooldown -= app.dt
    }
    if w.pulse_life > 0.0 {
        w.pulse_life -= app.dt
    }
    if w.card_fx > 0.0 {
        w.card_fx -= app.dt
    }
    if w.fire_cooldown > 0.0 {
        w.fire_cooldown -= app.dt
    }
    if w.invulnerable > 0.0 {
        w.invulnerable -= app.dt
    }
    if w.reload_timer > 0.0 {
        w.reload_timer -= app.dt;
        if w.reload_timer <= 0.0 {
            w.reload_timer = 0.0;
            w |> complete_reload();
            audio::sfx(app, audio::RELOAD_DONE);
        }
    } else if w.mag[w.weapon] <= 0 {
        // An empty magazine reloads itself as soon as the reserve allows it.
        w |> start_reload();
    }

    // Movement.
    var {dir_x: f64 = 0.0, dir_y: f64 = 0.0};
    let {
        held: i64 = app.down(),
        left: bool = held & ACTION_LEFT != 0,
        right: bool = held & ACTION_RIGHT != 0,
        up: bool = held & ACTION_UP != 0,
        down: bool = held & ACTION_DOWN != 0
    };
    if left {
        dir_x -= 1.0
    }
    if right {
        dir_x += 1.0
    }
    if up {
        dir_y -= 1.0
    }
    if down {
        dir_y += 1.0
    }
    if dir_x != 0.0 && dir_y != 0.0 {
        dir_x *= 0.7071;
        dir_y *= 0.7071;
    }
    let {
        blend: f64 = app.dt * 12.0 |> clamp_f64(0.0, 1.0),
        move_speed: f64 = PLAYER_SPEED + w.move_bonus
    };
    w.velocity_x += (dir_x * move_speed - w.velocity_x) * blend;
    w.velocity_y += (dir_y * move_speed - w.velocity_y) * blend;
    w.player_x += w.velocity_x * app.dt;
    w.player_y += w.velocity_y * app.dt;
    let edge: f64 = (ROOM_WALL + 8) as f64;
    w.player_x = w.player_x |> clamp_f64(edge, WIDTH as f64 - edge);
    w.player_y = w.player_y |> clamp_f64(edge, HEIGHT as f64 - edge);
    // The shop counter is solid: keep the player's body outside it.
    if w |> current_room_type() == ROOM_SHOP {
        let rx, ry, rw, rh = w |> shop_table_rect();
        let {
            radius: f64 = 15.0,
            near_x: f64 = clamp_f64(w.player_x, rx, rx + rw),
            near_y: f64 = clamp_f64(w.player_y, ry, ry + rh)
        };
        let {
            gap_x: f64 = w.player_x - near_x,
            gap_y: f64 = w.player_y - near_y,
            gap_sq: f64 = (w.player_x - near_x) * (w.player_x - near_x) + (w.player_y - near_y) * (w.player_y - near_y)
        };
        if gap_sq < radius * radius {
            if gap_sq > 0.0001 {
                let gap_len: f64 = gap_sq |> sqrt();
                w.player_x = near_x + gap_x / gap_len * radius;
                w.player_y = near_y + gap_y / gap_len * radius;
            } else {
                let {
                    to_left: f64 = w.player_x - rx,
                    to_right: f64 = rx + rw - w.player_x,
                    to_top: f64 = w.player_y - ry,
                    to_bottom: f64 = ry + rh - w.player_y
                };
                if to_top <= to_left && to_top <= to_right && to_top <= to_bottom {
                    w.player_y = ry - radius
                } else if to_bottom <= to_left && to_bottom <= to_right {
                    w.player_y = ry + rh + radius
                } else if to_left <= to_right {
                    w.player_x = rx - radius
                } else {
                    w.player_x = rx + rw + radius
                }
            }
        }
    }
}

pub fn update_enemies(w: &mut World, app: &mut App) {
    // Enemies: chase, shoot and stay apart.
    var enemy_speed: f64 = 42.0 + w.survived * 0.4;
    if enemy_speed > 120.0 {
        enemy_speed = 120.0
    }
    var move_index: i64 = 0;
    while move_index < ENEMY_COUNT {
        if w.enemy_alive[move_index] {
            let {
                chase_x: f64 = w.player_x - w.enemy_x[move_index],
                chase_y: f64 = w.player_y - w.enemy_y[move_index],
                chase_distance: f64 = chase_x * chase_x + chase_y * chase_y |> sqrt()
            };
            let pushing: bool = w.enemy_push_life[move_index] > 0.0;
            if w.enemy_stun[move_index] > 0.0 {
                w.enemy_stun[move_index] -= app.dt
            }
            if pushing {
                // Wave knockback: glide outward while the push fades to zero.
                w.enemy_push_life[move_index] -= app.dt;
                if w.enemy_push_life[move_index] < 0.0 {
                    w.enemy_push_life[move_index] = 0.0
                }
                let decay: f64 = w.enemy_push_life[move_index] / PUSH_TIME;
                w.enemy_x[move_index] += w.enemy_push_x[move_index] * decay * app.dt;
                w.enemy_y[move_index] += w.enemy_push_y[move_index] * decay * app.dt;
            } else if w.enemy_stun[move_index] <= 0.0 && chase_distance > 0.001 {
                var step_speed: f64 = enemy_speed * (w.enemy_kind[move_index] |> enemy_speed_scale());
                // Chargers lunge once they have a clean close shot.
                if w.enemy_kind[move_index] == KIND_CHARGER && chase_distance < 170.0 {
                    step_speed *= 1.35
                }
                let keep_away: f64 = w.enemy_kind[move_index] |> enemy_keep_away();
                if chase_distance > keep_away + 6.0 {
                    w.enemy_x[move_index] += chase_x / chase_distance * step_speed * app.dt;
                    w.enemy_y[move_index] += chase_y / chase_distance * step_speed * app.dt;
                } else if chase_distance < keep_away - 6.0 {
                    // Back off instead of crowding, leaving the player a lane.
                    w.enemy_x[move_index] -= chase_x / chase_distance * step_speed * 0.7 * app.dt;
                    w.enemy_y[move_index] -= chase_y / chase_distance * step_speed * 0.7 * app.dt;
                }
            }
            let enemy_edge: f64 = (ROOM_WALL + 8) as f64;
            w.enemy_x[move_index] = w.enemy_x[move_index] |> clamp_f64(enemy_edge,
                WIDTH as f64 - enemy_edge);
            w.enemy_y[move_index] = w.enemy_y[move_index] |> clamp_f64(enemy_edge,
                HEIGHT as f64 - enemy_edge);
            if w.enemy_fire[move_index] > 0.0 {
                w.enemy_fire[move_index] -= app.dt
            }
            if w.enemy_kind[move_index] == KIND_SHOOTER && w.wave_active && w.enemy_fire[move_index] <= 0.0 && chase_distance < 430.0 && chase_distance > 0.001 {
                let shot: i64 = &w.eb_life |> free_slot();
                if shot >= 0 {
                    let shot_speed: f64 = 150.0 + w.wave as f64 * 6.0;
                    w.eb_x[shot] = w.enemy_x[move_index];
                    w.eb_y[shot] = w.enemy_y[move_index];
                    w.eb_vx[shot] = chase_x / chase_distance * shot_speed;
                    w.eb_vy[shot] = chase_y / chase_distance * shot_speed;
                    w.eb_life[shot] = 5.0;
                    w.eb_bounce[shot] = 0;
                    w.enemy_fire[move_index] = 1.7 + (&mut w.rng |> rand_float(70)) / 100.0;
                }
            }
            let kind_now: i64 = w.enemy_kind[move_index];
            // Finish a telegraphed mage blink once its warning has elapsed.
            if kind_now == KIND_MAGE && w.enemy_warp_timer[move_index] > 0.0 {
                w.enemy_warp_timer[move_index] -= app.dt;
                if w.enemy_warp_timer[move_index] <= 0.0 {
                    w.enemy_warp_timer[move_index] = 0.0;
                    w.enemy_x[move_index] = w.enemy_warp_x[move_index];
                    w.enemy_y[move_index] = w.enemy_warp_y[move_index];
                    w |> mage_cast(app, move_index);
                    w.enemy_fire[move_index] = 3.4;
                }
            }
            // A wisp strafes sideways, which makes it hard to lead.
            if kind_now == KIND_WISP && chase_distance > 0.001 {
                let sway: f64 = ((app.time * 8.0 + move_index as f64) |> sin()) * 60.0 * app.dt;
                w.enemy_x[move_index] += -chase_y / chase_distance * sway;
                w.enemy_y[move_index] += chase_x / chase_distance * sway;
            }
            if kind_now == KIND_CROSS && w.wave_active && w.enemy_fire[move_index] <= 0.0 {
                let cross_speed: f64 = 130.0 + w.wave as f64 * 5.0;
                w |> fire_enemy_bullet(w.enemy_x[move_index],
                    w.enemy_y[move_index],
                    cross_speed,
                    0.0,
                    5.0);
                w |> fire_enemy_bullet(w.enemy_x[move_index],
                    w.enemy_y[move_index],
                    -cross_speed,
                    0.0,
                    5.0);
                w |> fire_enemy_bullet(w.enemy_x[move_index],
                    w.enemy_y[move_index],
                    0.0,
                    cross_speed,
                    5.0);
                w |> fire_enemy_bullet(w.enemy_x[move_index],
                    w.enemy_y[move_index],
                    0.0,
                    -cross_speed,
                    5.0);
                w.enemy_fire[move_index] = 2.3;
                audio::sfx(app, audio::CROSS_FIRE);
            } else if kind_now == KIND_SNIPER && w.wave_active && w.enemy_fire[move_index] <= 0.0 && chase_distance < 700.0 && chase_distance > 180.0 {
                let sniper_speed: f64 = 330.0 + w.wave as f64 * 7.0;
                w |> fire_enemy_bullet(w.enemy_x[move_index],
                    w.enemy_y[move_index],
                    chase_x / chase_distance * sniper_speed,
                    chase_y / chase_distance * sniper_speed,
                    3.5);
                w.enemy_fire[move_index] = 2.9;
                audio::sfx(app, audio::SNIPER_FIRE);
            } else if kind_now == KIND_SPAWNER && w.wave_active && w.enemy_fire[move_index] <= 0.0 {
                let spawn_roll: i64 = &mut w.rng |> random::next_range(2);
                var spawn_kind: i64 = KIND_PACK;
                if spawn_roll == 0 {
                    spawn_kind = KIND_SUICIDE
                }
                var {alive_now: i64 = 0, count_step: i64 = 0};
                while count_step < ENEMY_COUNT {
                    if w.enemy_alive[count_step] {
                        alive_now += 1
                    }
                    count_step += 1;
                }
                var minion_step: i64 = 0;
                // Stop feeding an already crowded room.
                while minion_step < 2 && alive_now < 12 {
                    let minion_slot: i64 = &w.enemy_alive |> free_enemy_slot();
                    if minion_slot >= 0 {
                        w |> init_enemy(minion_slot,
                            spawn_kind,
                            w.enemy_x[move_index] + 26.0 - 52.0 * minion_step as f64,
                            w.enemy_y[move_index] + 30.0);
                        // Spawner brood: half the health of a regular runner, so
                        // clearing them does not stall the room.
                        w.enemy_health[minion_slot] = (w.enemy_health[minion_slot] + 1) / 2;
                        if w.enemy_health[minion_slot] < 4 {
                            w.enemy_health[minion_slot] = 4
                        }
                        w.enemy_max[minion_slot] = w.enemy_health[minion_slot];
                        w.enemy_minion[minion_slot] = true;
                        alive_now += 1;
                    }
                    minion_step += 1;
                }
                w.enemy_fire[move_index] = 4.4;
                audio::sfx(app, audio::SPAWNER_SUMMON);
            } else if kind_now == KIND_BEAM && w.wave_active && w.enemy_fire[move_index] <= 0.0 && chase_distance < 460.0 {
                w.enemy_beam_charge[move_index] = 0.65;
                w.enemy_beam_y[move_index] = w.enemy_y[move_index];
                w.enemy_fire[move_index] = 3.6;
            } else if kind_now == KIND_MAGE && w.wave_active && w.enemy_fire[move_index] <= 0.0 {
                // Announce the arrival point first: the mage holds position
                // while a bright ring marks where it will blink in.
                let {
                    mage_angle: f64 = (&mut w.rng |> rand_float(628)) / 100.0,
                    mage_dist: f64 = 150.0 + (&mut w.rng |> rand_float(110))
                };
                w.enemy_warp_x[move_index] = w.player_x + (mage_angle |> cos()) * mage_dist |> clamp_f64(40.0,
                    (WIDTH - 30) as f64);
                w.enemy_warp_y[move_index] = w.player_y + (mage_angle |> sin()) * mage_dist |> clamp_f64(40.0,
                    (HEIGHT - 40) as f64);
                w.enemy_warp_timer[move_index] = 0.85;
                w.enemy_fire[move_index] = 1.5;
                audio::sfx(app, audio::MAGE_WARP);
            } else if kind_now == KIND_WISP && w.wave_active && w.enemy_fire[move_index] <= 0.0 && chase_distance > 0.001 {
                let wisp_speed: f64 = 250.0 + w.wave as f64 * 4.0;
                w |> fire_enemy_bullet(w.enemy_x[move_index],
                    w.enemy_y[move_index],
                    chase_x / chase_distance * wisp_speed,
                    chase_y / chase_distance * wisp_speed,
                    3.0);
                w.enemy_fire[move_index] = 0.9 + (&mut w.rng |> rand_float(40)) / 100.0;
            }
            if w.enemy_beam_charge[move_index] > 0.0 {
                w.enemy_beam_charge[move_index] -= app.dt;
                if w.enemy_beam_charge[move_index] <= 0.0 {
                    w.enemy_beam_charge[move_index] = 0.0;
                    w.enemy_beam_life[move_index] = 0.28;
                    audio::sfx(app, audio::BEAM_CHARGE);
                }
            } else if w.enemy_beam_life[move_index] > 0.0 {
                w.enemy_beam_life[move_index] -= app.dt;
                let {
                    beam_gap: f64 = w.player_y - w.enemy_beam_y[move_index],
                    beam_close: bool = beam_gap < 15.0,
                    beam_low: bool = beam_gap > -15.0
                };
                if beam_close && beam_low && w.invulnerable <= 0.0 {
                    w.invulnerable = w |> invulnerable_time();
                    w.lives -= 1;
                    audio::sfx(app, audio::BEAM_HIT);
                }
            }
        }
        move_index += 1;
    }
    var split_a: i64 = 0;
    while split_a < ENEMY_COUNT {
        if w.enemy_alive[split_a] {
            var split_b: i64 = split_a + 1;
            while split_b < ENEMY_COUNT {
                if w.enemy_alive[split_b] {
                    let {
                        apart_x: f64 = w.enemy_x[split_b] - w.enemy_x[split_a],
                        apart_y: f64 = w.enemy_y[split_b] - w.enemy_y[split_a],
                        apart: f64 = apart_x * apart_x + apart_y * apart_y |> sqrt()
                    };
                    if apart > 0.001 && apart < 44.0 {
                        let push: f64 = (44.0 - apart) * 0.5;
                        w.enemy_x[split_a] -= apart_x / apart * push;
                        w.enemy_y[split_a] -= apart_y / apart * push;
                        w.enemy_x[split_b] += apart_x / apart * push;
                        w.enemy_y[split_b] += apart_y / apart * push;
                    }
                }
                split_b += 1;
            }
        }
        split_a += 1;
    }
}

// Small helpers keep each pattern readable while the fight grows.
pub fn boss_laser(w: &mut World, index: i64, y: f64) {
    w.laser_phase[index] = 1;
    w.laser_timer[index] = 0.85;
    w.laser_y[index] = y |> clamp_f64(64.0, (HEIGHT - 30) as f64);
}

pub fn boss_meteors(w: &mut World, count: i64) {
    var {spawned: i64 = 0, slot: i64 = 0};
    while slot < METEOR_COUNT && spawned < count {
        if !w.meteor_active[slot] {
            w.meteor_x[slot] = 60.0 + (&mut w.rng |> rand_float(WIDTH - 120));
            w.meteor_y[slot] = 80.0 + (&mut w.rng |> rand_float(HEIGHT - 160));
            w.meteor_timer[slot] = 1.0;
            w.meteor_active[slot] = true;
            spawned += 1;
        }
        slot += 1;
    }
}

pub fn boss_summon(w: &mut World, kind: i64, count: i64) {
    var index: i64 = 0;
    while index < count {
        let slot: i64 = &w.enemy_alive |> free_enemy_slot();
        if slot >= 0 {
            w |> init_enemy(slot,
                kind,
                w.enemy_x[w.boss_slot] + 40.0 - 80.0 * index as f64,
                w.enemy_y[w.boss_slot] + 50.0);
        }
        index += 1;
    }
}

pub fn update_boss(w: &mut World, app: &mut App) {
    // Eight-step rotation: rings, meteors, summons, lasers, a laser/meteor
    // combination, a mixed summon, a triple laser and a rare wall ring.
    if w.wave_active && w.boss_slot >= 0 && w.enemy_alive[w.boss_slot] {
        w.boss_ability -= app.dt;
        if w.boss_ability <= 0.0 {
            if w.boss_step == 0 {
                var ring_i: i64 = 0;
                while ring_i < 14 {
                    let ring_slot: i64 = &w.eb_life |> free_slot();
                    if ring_slot >= 0 {
                        let ring_angle: f64 = 6.283185307179586 * ring_i as f64 / 14.0 + app.time * 0.6;
                        w.eb_x[ring_slot] = w.enemy_x[w.boss_slot];
                        w.eb_y[ring_slot] = w.enemy_y[w.boss_slot];
                        w.eb_vx[ring_slot] = (ring_angle |> cos()) * 110.0;
                        w.eb_vy[ring_slot] = (ring_angle |> sin()) * 110.0;
                        w.eb_life[ring_slot] = 6.0;
                        w.eb_bounce[ring_slot] = 1;
                    }
                    ring_i += 1;
                }
                audio::sfx(app, audio::BOSS_RING);
            } else if w.boss_step == 1 {
                w |> boss_meteors(3);
                audio::sfx(app, audio::BOSS_METEOR);
            } else if w.boss_step == 2 {
                let summon_roll: i64 = &mut w.rng |> random::next_range(3);
                if summon_roll == 0 {
                    w |> boss_summon(KIND_CHARGER, 2);
                } else if summon_roll == 1 {
                    w |> boss_summon(KIND_CROSS, 2);
                } else {
                    w |> boss_summon(KIND_SNIPER, 2);
                }
                audio::sfx(app, audio::BOSS_SUMMON);
            } else if w.boss_step == 3 {
                w |> boss_laser(0, w.player_y - 62.0);
                w |> boss_laser(1, w.player_y + 62.0);
                audio::sfx(app, audio::BOSS_LASER);
            } else if w.boss_step == 4 {
                // Beams plus ground explosives: move early or eat both.
                w |> boss_meteors(3);
                w |> boss_laser(0, w.player_y);
                audio::sfx(app, audio::BOSS_COMBO);
            } else if w.boss_step == 5 {
                w |> boss_summon(KIND_CHARGER, 1);
                w |> boss_summon(KIND_MAGE, 1);
                audio::sfx(app, audio::BOSS_GUARD);
            } else if w.boss_step == 6 {
                w |> boss_laser(0, w.player_y - 100.0);
                w |> boss_laser(1, w.player_y);
                w |> boss_laser(2, w.player_y + 100.0);
                audio::sfx(app, audio::BOSS_LASER);
            } else {
                var wall_slot: i64 = 0;
                while wall_slot < WALL_COUNT {
                    w.wall_orbit[wall_slot] = 6.283185307179586 * wall_slot as f64 / WALL_COUNT as f64;
                    w.wall_x[wall_slot] = w.enemy_x[w.boss_slot] + (w.wall_orbit[wall_slot] |> cos()) * WALL_ORBIT;
                    w.wall_y[wall_slot] = w.enemy_y[w.boss_slot] + (w.wall_orbit[wall_slot] |> sin()) * WALL_ORBIT;
                    w.wall_life[wall_slot] = 6.0;
                    w.wall_health[wall_slot] = WALL_HEALTH;
                    wall_slot += 1;
                }
                audio::sfx(app, audio::BOSS_SHIELD);
            }
            w.boss_step = (w.boss_step + 1) % 8;
            w.boss_ability = 1.9;
        }
    }
}

pub fn update_hazards(w: &mut World, app: &mut App) {
    // Meteorites and the telegraphed laser.
    var meteor_step: i64 = 0;
    while meteor_step < METEOR_COUNT {
        if w.meteor_active[meteor_step] {
            w.meteor_timer[meteor_step] -= app.dt;
            if w.meteor_timer[meteor_step] <= 0.0 {
                w.meteor_active[meteor_step] = false;
                let {
                    impact_dx: f64 = w.player_x - w.meteor_x[meteor_step],
                    impact_dy: f64 = w.player_y - w.meteor_y[meteor_step]
                };
                if impact_dx * impact_dx + impact_dy * impact_dy < 46.0 * 46.0 && w.invulnerable <= 0.0 {
                    w.invulnerable = w |> invulnerable_time();
                    w.lives -= 1;
                    audio::sfx(app, audio::METEOR_HIT);
                }
                var impact_burst: i64 = 0;
                while impact_burst < 6 {
                    let {
                        meteor_slot_particle: i64 = (meteor_step * 6 + impact_burst) % PARTICLE_COUNT,
                        meteor_burst_angle: f64 = 6.283185307179586 * impact_burst as f64 / 6.0
                    };
                    w.particle_x[meteor_slot_particle] = w.meteor_x[meteor_step];
                    w.particle_y[meteor_slot_particle] = w.meteor_y[meteor_step];
                    w.particle_vx[meteor_slot_particle] = (meteor_burst_angle |> cos()) * 180.0;
                    w.particle_vy[meteor_slot_particle] = (meteor_burst_angle |> sin()) * 180.0;
                    w.particle_life[meteor_slot_particle] = 0.5;
                    w.particle_tint[meteor_slot_particle] = SUICIDE_COLOR;
                    impact_burst += 1;
                }
            }
        }
        meteor_step += 1;
    }
    var laser_step: i64 = 0;
    while laser_step < LASER_COUNT {
        if w.laser_phase[laser_step] == 1 {
            w.laser_timer[laser_step] -= app.dt;
            if w.laser_timer[laser_step] <= 0.0 {
                w.laser_phase[laser_step] = 2;
                w.laser_timer[laser_step] = 0.4;
                audio::sfx(app, audio::LASER_CHARGE);
            }
        } else if w.laser_phase[laser_step] == 2 {
            w.laser_timer[laser_step] -= app.dt;
            let {
                beam_dy: f64 = w.player_y - w.laser_y[laser_step],
                beam_close: bool = beam_dy < 16.0,
                beam_low: bool = beam_dy > -16.0
            };
            if beam_close && beam_low && w.invulnerable <= 0.0 {
                w.invulnerable = w |> invulnerable_time();
                w.lives -= 1;
                audio::sfx(app, audio::LASER_HIT);
            }
            if w.laser_timer[laser_step] <= 0.0 {
                w.laser_phase[laser_step] = 0
            }
        }
        laser_step += 1;
    }
    var wall_step: i64 = 0;
    while wall_step < WALL_COUNT {
        if w.wall_life[wall_step] > 0.0 {
            w.wall_life[wall_step] -= app.dt;
            w.wall_orbit[wall_step] += app.dt * 0.9;
            if w.boss_slot >= 0 && w.enemy_alive[w.boss_slot] {
                w.wall_x[wall_step] = w.enemy_x[w.boss_slot] + (w.wall_orbit[wall_step] |> cos()) * WALL_ORBIT;
                w.wall_y[wall_step] = w.enemy_y[w.boss_slot] + (w.wall_orbit[wall_step] |> sin()) * WALL_ORBIT;
            }
            if w.wall_life[wall_step] <= 0.0 {
                w.wall_health[wall_step] = 0
            }
        }
        wall_step += 1;
    }
}

pub fn spawn_player_bullet(w: &mut World, ox: f64, oy: f64, dx: f64, dy: f64, slot: i64) {
    let bullet: i64 = &w.bullet_life |> free_slot();
    if bullet >= 0 {
        let stats: WeaponStats = w |> gun_stats(slot);
        w.bullet_x[bullet] = ox;
        w.bullet_y[bullet] = oy;
        w.bullet_vx[bullet] = dx * stats.speed;
        w.bullet_vy[bullet] = dy * stats.speed;
        w.bullet_life[bullet] = stats.range / stats.speed;
        w.bullet_weapon[bullet] = slot;
        w.bullet_damage[bullet] = stats.damage;
        w.bullet_hit[bullet] = 0;
    }
}

// Fire from one hand's muzzle toward the target point, with an optional angle
// offset for the spread of Double Shot.
pub fn spawn_from_muzzle(w: &mut World, hand: i64, target_x: f64, target_y: f64, spread: f64) {
    let mx, my = w |> player_muzzle(hand);
    var {dir_x: f64 = target_x - mx, dir_y: f64 = target_y - my};
    var length: f64 = dir_x * dir_x + dir_y * dir_y |> sqrt();
    if length < 0.001 {
        dir_x = w.aim_dx;
        dir_y = w.aim_dy;
        length = dir_x * dir_x + dir_y * dir_y |> sqrt();
    }
    if length < 0.001 {
        dir_x = 1.0;
        dir_y = 0.0;
    } else {
        dir_x /= length;
        dir_y /= length;
    }
    let {
        cs: f64 = spread |> cos(),
        sn: f64 = spread |> sin(),
        rx: f64 = dir_x * cs - dir_y * sn,
        ry: f64 = dir_x * sn + dir_y * cs
    };
    w |> spawn_player_bullet(mx, my, rx, ry, w.weapon);
}

// Pick a card that differs from the ones already stored in the earlier slots.
// The retry count is bounded so a cold RNG can never leave the chest stuck.
// Pick a card in [low, high] that differs from the ones already stored in the
// earlier slots. The retry count is bounded so a cold RNG can never leave the
// chest stuck.
pub fn roll_card(w: &mut World, slot: i64, low: i64, high: i64) -> i64 {
    var {value: i64 = 0, tries: i64 = 0};
    while tries < 64 {
        value = low + (&mut w.rng |> random::next_range(high - low + 1));
        var {clashes: bool = false, check: i64 = 0};
        while check < slot {
            if w.card_choice[check] == value {
                clashes = true
            }
            check += 1;
        }
        if !clashes {
            ret value
        }
        tries += 1;
    }
    var fallback: i64 = low;
    while fallback < high && fallback == w.card_choice[0] {
        fallback += 1;
    }
    fallback
}

// Keep the offer ordered: common on the left, the most special on the right.
pub fn sort_offer(w: &mut World) {
    if w.card_choice[0] |> card_rarity() > w.card_choice[1] |> card_rarity() {
        let swap_left: i64 = w.card_choice[0];
        w.card_choice[0] = w.card_choice[1];
        w.card_choice[1] = swap_left;
    }
    if w.card_choice[1] |> card_rarity() > w.card_choice[2] |> card_rarity() {
        let swap_right: i64 = w.card_choice[1];
        w.card_choice[1] = w.card_choice[2];
        w.card_choice[2] = swap_right;
    }
    if w.card_choice[0] |> card_rarity() > w.card_choice[1] |> card_rarity() {
        let swap_again: i64 = w.card_choice[0];
        w.card_choice[0] = w.card_choice[1];
        w.card_choice[1] = swap_again;
    }
}

// A level reward offers three cards, and every one of them is common or rare.
pub fn roll_offer(w: &mut World) {
    w.card_notice = 0.0;
    w.card_choice[0] = w |> roll_card(0, 0, 7);
    w.card_choice[1] = w |> roll_card(1, 0, 7);
    w.card_choice[2] = w |> roll_card(2, 0, 7);
    w |> sort_offer();
}

// A chest gives one free card straight from the high-tier pool.
pub fn open_chest(w: &mut World, app: &mut App) {
    let card: i64 = w |> roll_high_card();
    w |> grant_card(card);
    w.chest_open = true;
    w.map_looted[w.room_y * MAP_SIZE + w.room_x] = true;
    audio::{
        sfx(app, audio::CHEST_OPEN),
        card_acquired(app),
    }
}

// XP is only granted by real enemies. Spawner brood is marked as a minion and
// gives neither experience nor drops, so a summoner cannot be farmed.
pub fn grant_xp(w: &mut World, amount: i64) {
    w.xp += amount;
    while w.xp >= w.xp_next {
        w.xp -= w.xp_next;
        w.level += 1;
        w.pending_levels += 1;
        w.xp_next = LEVEL_XP_BASE + (w.level - 1) * LEVEL_XP_STEP;
    }
}

fn start_level_offer(w: &mut World, app: &mut App) {
    w.pending_levels -= 1;
    w.card_active = true;
    w.card_focus = 0;
    w.card_level_up = true;
    w.card_rerolls = 2;
    w.card_offer_ready = true;
    w |> roll_offer();
    audio::level_up(app);
}

// Shared enemy death: burst, splitter shards, loot, and the kill sound.
pub fn defeat_enemy(w: &mut World, app: &mut App, index: i64) {
    w.enemy_alive[index] = false;
    if !w.enemy_minion[index] {
        var xp_gain: i64 = 8 + w.wave * 2;
        if w.enemy_kind[index] == KIND_BOSS {
            xp_gain = 90
        } else if w.enemy_kind[index] == KIND_SPAWNER {
            xp_gain += 8
        }
        w |> grant_xp(xp_gain);
    }
    var burst: i64 = 0;
    while burst < 8 {
        let {
            burst_slot: i64 = (index * 8 + burst) % PARTICLE_COUNT,
            burst_angle: f64 = 6.283185307179586 * burst as f64 / 8.0
        };
        w.particle_x[burst_slot] = w.enemy_x[index];
        w.particle_y[burst_slot] = w.enemy_y[index];
        w.particle_vx[burst_slot] = (burst_angle |> cos()) * 190.0;
        w.particle_vy[burst_slot] = (burst_angle |> sin()) * 190.0;
        w.particle_life[burst_slot] = 0.7;
        w.particle_tint[burst_slot] = ENEMY_COLOR;
        burst += 1;
    }
    if w.enemy_kind[index] == KIND_SPLITTER {
        var shard: i64 = 0;
        while shard < 2 {
            let shard_slot: i64 = &w.enemy_alive |> free_enemy_slot();
            if shard_slot >= 0 {
                w.enemy_x[shard_slot] = (w.enemy_x[index] + shard as f64 * 26.0 - 13.0) |> clamp_f64(40.0,
                    (WIDTH - 40) as f64);
                w.enemy_y[shard_slot] = w.enemy_y[index] + 14.0 |> clamp_f64(40.0,
                    (HEIGHT - 40) as f64);
                w.enemy_kind[shard_slot] = KIND_SUICIDE;
                w.enemy_minion[shard_slot] = false;
                w.enemy_health[shard_slot] = KIND_SUICIDE |> enemy_health_for(w.wave);
                w.enemy_max[shard_slot] = w.enemy_health[shard_slot];
                w.enemy_flash[shard_slot] = 0.0;
                w.enemy_stun[shard_slot] = 0.0;
                w.enemy_charge[shard_slot] = 0.0;
                w.enemy_shock_jumped[shard_slot] = false;
                w.enemy_fire[shard_slot] = 1.0;
                w.enemy_alive[shard_slot] = true;
            }
            shard += 1;
        }
    }
    // Summoned brood feeds the room, not the player.
    if w.enemy_minion[index] {
        audio::sfx(app, audio::ENEMY_DEATH);
        ret;
    }
    // Coins are the guaranteed part of a kill; weak enemies and summoned
    // brood skip this, and the amount scales with the enemy kind.
    w |> drop_coins(index);
    // Loot is a roll: half the kills drop nothing, medium ammo is the common
    // drop, and heavy ammo and a heart share the rest. Light ammo never drops
    // because the primary weapon is endless.
    let loot_roll: i64 = &mut w.rng |> random::next_range(100);
    if loot_roll >= 50 {
        if loot_roll < 80 {
            w |> drop_ammo(w.enemy_x[index], w.enemy_y[index], 1);
        } else if loot_roll < 90 {
            w |> drop_ammo(w.enemy_x[index], w.enemy_y[index], 2);
        } else if loot_roll < 100 && !w.heart_active {
            w.heart_active = true;
            w.heart_x = w.enemy_x[index] |> clamp_f64(40.0, (WIDTH - 40) as f64);
            w.heart_y = w.enemy_y[index] |> clamp_f64(60.0, (HEIGHT - 40) as f64);
        }
    }
    if w.enemy_kind[index] == KIND_BOSS {
        var boss_drop: i64 = 0;
        while boss_drop < 4 {
            w |> drop_ammo(w.enemy_x[index] + (boss_drop as f64 - 2.0) * 20.0,
                w.enemy_y[index] + 20.0,
                1);
            boss_drop += 1;
        }
        var boss_heavy: i64 = 0;
        while boss_heavy < 2 {
            w |> drop_ammo(w.enemy_x[index] + (boss_heavy as f64 - 0.5) * 20.0,
                w.enemy_y[index] + 34.0,
                2);
            boss_heavy += 1;
        }
    }
    audio::sfx(app, audio::ENEMY_DEATH);
}

// Called every frame while the sonar ring is alive. The expanding front picks
// up enemies and bullets as it reaches them: enemies get a fading outward
// shove and enemy bullets are knocked away instead of vanishing all at once.
pub fn sonar_field(w: &mut World, dt: f64) {
    let {
        wave_radius: f64 = (1.0 - w.pulse_life / 0.5) * SONAR_RADIUS,
        wave_step: f64 = dt / 0.5 * SONAR_RADIUS
    };
    let inner_radius: f64 = if wave_radius - wave_step - 10.0 > 0.0 { wave_radius - wave_step - 10.0 } else { 0.0 };
    var enemy_index: i64 = 0;
    while enemy_index < ENEMY_COUNT {
        if w.enemy_alive[enemy_index] && w.enemy_push_life[enemy_index] <= 0.0 {
            let {
                push_dx: f64 = w.enemy_x[enemy_index] - w.pulse_x,
                push_dy: f64 = w.enemy_y[enemy_index] - w.pulse_y,
                push_distance: f64 = sqrt(push_dx * push_dx + push_dy * push_dy)
            };
            if push_distance > 0.5 && push_distance <= wave_radius && push_distance >= inner_radius {
                let enemy_push_speed: f64 = 420.0;
                w.enemy_push_x[enemy_index] = push_dx / push_distance * enemy_push_speed;
                w.enemy_push_y[enemy_index] = push_dy / push_distance * enemy_push_speed;
                w.enemy_push_life[enemy_index] = PUSH_TIME;
            }
        }
        enemy_index += 1;
    }
    var bullet_index: i64 = 0;
    while bullet_index < EBULLET_COUNT {
        if w.eb_life[bullet_index] > 0.0 {
            let {
                clear_dx: f64 = w.eb_x[bullet_index] - w.pulse_x,
                clear_dy: f64 = w.eb_y[bullet_index] - w.pulse_y,
                clear_distance: f64 = sqrt(clear_dx * clear_dx + clear_dy * clear_dy)
            };
            if clear_distance <= wave_radius {
                var {dir_x: f64 = 0.0, dir_y: f64 = 0.0};
                if clear_distance > 0.5 {
                    dir_x = clear_dx / clear_distance;
                    dir_y = clear_dy / clear_distance;
                } else {
                    let shot_speed: f64 = w.eb_vx[bullet_index] * w.eb_vx[bullet_index] + w.eb_vy[bullet_index] * w.eb_vy[bullet_index] |> sqrt();
                    if shot_speed > 0.001 {
                        dir_x = -w.eb_vx[bullet_index] / shot_speed;
                        dir_y = -w.eb_vy[bullet_index] / shot_speed;
                    } else {
                        dir_y = -1.0
                    }
                }
                let bullet_push_speed: f64 = 360.0;
                w.eb_vx[bullet_index] = dir_x * bullet_push_speed;
                w.eb_vy[bullet_index] = dir_y * bullet_push_speed;
                w.eb_bounce[bullet_index] = 0;
            }
        }
        bullet_index += 1;
    }
}

pub fn update_combat(w: &mut World, app: &mut App) {
    // A pending level reward takes priority over the chest: the player must
    // pick one of three cards before the room continues.
    if w.pending_levels > 0 && !w.card_active {
        w |> start_level_offer(app);
        ret;
    }
    let held: i64 = app.down();

    if app.just_pressed(ACTION_USE) {
        if w |> current_room_type() == ROOM_ARTILLERY {
            if !w.chest_open {
                let {
                    chest_dx: f64 = w.player_x - w.chest_x,
                    chest_dy: f64 = w.player_y - w.chest_y
                };
                if chest_dx * chest_dx + chest_dy * chest_dy < 58.0 * 58.0 {
                    w |> open_chest(app);
                }
            }
        } else if current_room_type(w) == ROOM_SHOP && near_shop(w) {
            w.shop_active = true;
            w.shop_ready = true;
            w.shop_focus = 0;
            w.shop_notice = 0.0;
            w.shop_talk = (w.shop_talk + 1) % SHOP_LINES;
            audio::sfx(app, audio::UI_MENU_CODEX);
        }
    }

    // Sonar: right click (or Enter) starts a wave that keeps clearing enemy
    // projectiles and pushing enemies for as long as the pulse is alive.
    let sonar_pressed: bool = app.input.right_clicked || app.just_pressed(ACTION_ACCEPT);
    if sonar_pressed && w.cooldown <= 0.0 {
        w.cooldown = w |> sonar_cooldown_for();
        w.pulse_x = w.player_x;
        w.pulse_y = w.player_y;
        w.pulse_life = 0.5;
        audio::sfx(app, audio::SONAR);
    }
    if w.pulse_life > 0.0 {
        w |> sonar_field(app.dt);
    }

    if app.just_pressed(ACTION_RETRY) {
        if w |> start_reload() {
            audio::sfx(app, audio::RELOAD_START);
        }
    }

    // Weapon selection.
    if app.just_pressed(ACTION_WEAPON_1) {
        w.weapon = 0;
        audio::sfx(app, audio::WEAPON_SWITCH);
    }
    if app.just_pressed(ACTION_WEAPON_2) {
        w.weapon = 1;
        audio::sfx(app, audio::WEAPON_SWITCH);
    }
    if app.just_pressed(ACTION_WEAPON_3) {
        w.weapon = 2;
        audio::sfx(app, audio::WEAPON_SWITCH);
    }

    // Firing: the cursor sets the direction. Arrow keys fire in their own
    // direction and hide the mouse reticle; moving the mouse brings it back.
    let {
        fire_left: bool = held & ACTION_FIRE_LEFT != 0,
        fire_right: bool = held & ACTION_FIRE_RIGHT != 0,
        fire_up: bool = held & ACTION_FIRE_UP != 0,
        fire_down: bool = held & ACTION_FIRE_DOWN != 0
    };
    if app.just_pressed(ACTION_FIRE_LEFT) || app.just_pressed(ACTION_FIRE_RIGHT) || app.just_pressed(ACTION_FIRE_UP) || app.just_pressed(ACTION_FIRE_DOWN) {
        w.mouse_aim = false
    }
    if app.input.mouse_moved {
        w.mouse_aim = true
    }
    var {
        fire_dx: f64 = app.input.mouse_x as f64 - w.player_x,
        fire_dy: f64 = app.input.mouse_y as f64 - w.player_y
    };
    if fire_left || fire_right || fire_up || fire_down {
        fire_dx = 0.0;
        fire_dy = 0.0;
        if fire_left {
            fire_dx -= 1.0
        }
        if fire_right {
            fire_dx += 1.0
        }
        if fire_up {
            fire_dy -= 1.0
        }
        if fire_down {
            fire_dy += 1.0
        }
    }
    var fire_length: f64 = fire_dx * fire_dx + fire_dy * fire_dy |> sqrt();
    if fire_length > 0.001 {
        fire_dx /= fire_length;
        fire_dy /= fire_length;
    } else {
        fire_dx = w.aim_dx;
        fire_dy = w.aim_dy;
        fire_length = fire_dx * fire_dx + fire_dy * fire_dy |> sqrt();
        if fire_length < 0.001 {
            fire_dx = 1.0;
            fire_dy = 0.0;
            fire_length = 1.0;
        }
    }
    w.aim_dx = fire_dx;
    w.aim_dy = fire_dy;
    let {
        key_fire: bool = fire_left || fire_right || fire_up || fire_down,
        v_held: bool = held & ACTION_AKIMBO != 0,
        weapon_stats_now: WeaponStats = w |> gun_stats(w.weapon)
    };
    let {
        akimbo: bool = v_held && w.weapon == 0,
        wants_fire: bool = key_fire || !w.fire_hold && app.input.mouse_down || akimbo,
        target_x: f64 = if key_fire { w.player_x + fire_dx * 2000.0 } else { app.input.mouse_x as f64 },
        target_y: f64 = if key_fire { w.player_y + fire_dy * 2000.0 } else { app.input.mouse_y as f64 }
    };
    if wants_fire && w.fire_cooldown <= 0.0 && w.reload_timer <= 0.0 && w.mag[w.weapon] > 0 {
        let spent: i64 = if akimbo && w.mag[0] >= 2 { 2 } else { 1 };
        w.mag[w.weapon] -= spent;
        w.fire_cooldown = weapon_stats_now.cooldown;
        if akimbo {
            w |> spawn_from_muzzle(1, target_x, target_y, 0.0);
            if spent >= 2 {
                w |> spawn_from_muzzle(-1, target_x, target_y, 0.0);
            }
        } else if w.double_shot {
            w |> spawn_from_muzzle(1, target_x, target_y, -0.11);
            w |> spawn_from_muzzle(1, target_x, target_y, 0.11);
        } else {
            w |> spawn_from_muzzle(1, target_x, target_y, 0.0);
        }
        if w.weapon == 2 {
            audio::sfx(app, audio::SHOT_HEAVY);
        } else if w.weapon == 1 {
            audio::sfx(app, audio::SHOT_MEDIUM);
        } else {
            audio::sfx(app, audio::SHOT_LIGHT);
        }
    }

    // Player bullets fly over the player's own shields and enemies take damage.
    var bullet_step: i64 = 0;
    while bullet_step < BULLET_COUNT {
        if w.bullet_life[bullet_step] > 0.0 {
            w.bullet_life[bullet_step] -= app.dt;
            w.bullet_x[bullet_step] += w.bullet_vx[bullet_step] * app.dt;
            w.bullet_y[bullet_step] += w.bullet_vy[bullet_step] * app.dt;
            if w.bullet_x[bullet_step] < -8.0 || w.bullet_x[bullet_step] > (WIDTH + 8) as f64 || w.bullet_y[bullet_step] < -8.0 || w.bullet_y[bullet_step] > (HEIGHT + 8) as f64 {
                if w.wrap_bullets {
                    // Long Barrel: leave one edge and re-enter on the other.
                    if w.bullet_x[bullet_step] < -8.0 {
                        w.bullet_x[bullet_step] = (WIDTH + 7) as f64
                    } else if w.bullet_x[bullet_step] > (WIDTH + 8) as f64 {
                        w.bullet_x[bullet_step] = -7.0
                    }
                    if w.bullet_y[bullet_step] < -8.0 {
                        w.bullet_y[bullet_step] = (HEIGHT + 7) as f64
                    } else if w.bullet_y[bullet_step] > (HEIGHT + 8) as f64 {
                        w.bullet_y[bullet_step] = -7.0
                    }
                } else {
                    w.bullet_life[bullet_step] = 0.0
                }
            }
            if w.bullet_life[bullet_step] > 0.0 {
                let shot_stats: WeaponStats = w |> gun_stats(w.bullet_weapon[bullet_step]);
                if w.homing {
                    var {
                        homing_target: i64 = -1,
                        homing_score: f64 = 1.0e30,
                        homing_dist: f64 = 0.0
                    };
                    let bullet_speed: f64 = w.bullet_vx[bullet_step] * w.bullet_vx[bullet_step] + w.bullet_vy[bullet_step] * w.bullet_vy[bullet_step] |> sqrt();
                    var homing_probe: i64 = 0;
                    while homing_probe < ENEMY_COUNT {
                        if w.enemy_alive[homing_probe] {
                            let {
                                hx: f64 = w.enemy_x[homing_probe] - w.bullet_x[bullet_step],
                                hy: f64 = w.enemy_y[homing_probe] - w.bullet_y[bullet_step],
                                hd: f64 = hx * hx + hy * hy
                            };
                            if hd < HOMING_RANGE * HOMING_RANGE {
                                let homing_len: f64 = hd |> sqrt();
                                // Prefer targets in front without excluding a
                                // close enemy just behind the round.
                                var facing: f64 = 0.0;
                                if bullet_speed * homing_len > 0.001 {
                                    facing = (w.bullet_vx[bullet_step] * hx + w.bullet_vy[bullet_step] * hy) / (bullet_speed * homing_len)
                                }
                                let score: f64 = hd * (1.5 - facing);
                                if score < homing_score {
                                    homing_score = score;
                                    homing_dist = hd;
                                    homing_target = homing_probe;
                                }
                            }
                        }
                        homing_probe += 1;
                    }
                    if homing_target >= 0 && homing_dist > 0.001 {
                        let {
                            aim_len: f64 = homing_dist |> sqrt(),
                            want_vx: f64 = (w.enemy_x[homing_target] - w.bullet_x[bullet_step]) / aim_len * bullet_speed,
                            want_vy: f64 = (w.enemy_y[homing_target] - w.bullet_y[bullet_step]) / aim_len * bullet_speed
                        };
                        var turn: f64 = HOMING_TURN * app.dt * 60.0;
                        if turn > 0.5 {
                            turn = 0.5
                        }
                        w.bullet_vx[bullet_step] += (want_vx - w.bullet_vx[bullet_step]) * turn;
                        w.bullet_vy[bullet_step] += (want_vy - w.bullet_vy[bullet_step]) * turn;
                    }
                }
                // Boss defenses are breakable shields: a hit drains their
                // small health pool instead of passing straight through.
                var {wall_hit: i64 = -1, wall_probe: i64 = 0};
                while wall_probe < WALL_COUNT {
                    if w.wall_life[wall_probe] > 0.0 {
                        let {
                            wall_dx: f64 = w.wall_x[wall_probe] - w.bullet_x[bullet_step],
                            wall_dy: f64 = w.wall_y[wall_probe] - w.bullet_y[bullet_step],
                            wall_reach: f64 = (WALL_RADIUS + shot_stats.radius + 3) as f64
                        };
                        if wall_dx * wall_dx + wall_dy * wall_dy < wall_reach * wall_reach {
                            wall_hit = wall_probe;
                            break;
                        }
                    }
                    wall_probe += 1;
                }
                if wall_hit >= 0 {
                    w.bullet_life[bullet_step] = 0.0;
                    w.wall_health[wall_hit] -= shot_stats.damage;
                    var wall_sparks: i64 = 0;
                    while wall_sparks < 3 {
                        let wall_spark_slot: i64 = (bullet_step * 3 + wall_sparks) % PARTICLE_COUNT;
                        w.particle_x[wall_spark_slot] = w.bullet_x[bullet_step];
                        w.particle_y[wall_spark_slot] = w.bullet_y[bullet_step];
                        w.particle_vx[wall_spark_slot] = (wall_sparks as f64 - 1.0) * 70.0;
                        w.particle_vy[wall_spark_slot] = -90.0;
                        w.particle_life[wall_spark_slot] = 0.3;
                        w.particle_tint[wall_spark_slot] = 205 |> rgb(160, 255);
                        wall_sparks += 1;
                    }
                    if w.wall_health[wall_hit] <= 0 {
                        w.wall_health[wall_hit] = 0;
                        w.wall_life[wall_hit] = 0.0;
                        audio::sfx(app, audio::SHIELD_BREAK);
                    }
                }
                var {hit_enemy: i64 = -1, probe: i64 = 0};
                while probe < ENEMY_COUNT && w.bullet_life[bullet_step] > 0.0 {
                    if w.enemy_alive[probe] && (w.bullet_hit[bullet_step] & (1 as i64 << probe)) == 0 {
                        let {
                            shot_x: f64 = w.enemy_x[probe] - w.bullet_x[bullet_step],
                            shot_y: f64 = w.enemy_y[probe] - w.bullet_y[bullet_step],
                            shot_reach: f64 = (enemy_radius_for(w.enemy_kind[probe]) + shot_stats.radius + 4) as f64
                        };
                        if shot_x * shot_x + shot_y * shot_y < shot_reach * shot_reach {
                            hit_enemy = probe;
                            break;
                        }
                    }
                    probe += 1;
                }
                if hit_enemy >= 0 {
                    w.enemy_health[hit_enemy] -= w.bullet_damage[bullet_step];
                    w.enemy_flash[hit_enemy] = 0.12;
                    if w.shock_weapon && w.bullet_weapon[bullet_step] == 0 {
                        w.enemy_charge[hit_enemy] = SHOCK_CHARGE_TIME;
                        w.enemy_shock_jumped[hit_enemy] = false;
                    }
                    var sparks: i64 = 0;
                    while sparks < 4 {
                        let {
                            spark_slot: i64 = (bullet_step * 4 + sparks) % PARTICLE_COUNT,
                            spark_angle: f64 = 6.283185307179586 * sparks as f64 / 4.0
                        };
                        w.particle_x[spark_slot] = w.bullet_x[bullet_step];
                        w.particle_y[spark_slot] = w.bullet_y[bullet_step];
                        w.particle_vx[spark_slot] = (spark_angle |> cos()) * 90.0;
                        w.particle_vy[spark_slot] = (spark_angle |> sin()) * 90.0;
                        w.particle_life[spark_slot] = 0.35;
                        w.particle_tint[spark_slot] = shot_stats.color;
                        sparks += 1;
                    }
                    let {
                        medium_round: bool = w.bullet_weapon[bullet_step] == 1,
                        heavy_round: bool = w.bullet_weapon[bullet_step] == 2
                    };
                    if medium_round || w.pierce_bonus > 0 {
                        // Pierce: mark this enemy, spend range, lose damage.
                        w.bullet_hit[bullet_step] |= 1 as i64 << hit_enemy;
                        w.bullet_life[bullet_step] *= PIERCE_LIFE_KEEP;
                        var piercing_damage: i64 = w.bullet_damage[bullet_step] * 3 / 5;
                        if piercing_damage < 1 {
                            piercing_damage = 1
                        }
                        w.bullet_damage[bullet_step] = piercing_damage;
                    } else {
                        w.bullet_life[bullet_step] = 0.0
                    }
                    if w.enemy_health[hit_enemy] <= 0 {
                        w |> defeat_enemy(app, hit_enemy);
                    } else {
                        audio::sfx(app, audio::ENEMY_HURT);
                    }
                    if heavy_round {
                        // Heavy rounds detonate and splash nearby enemies.
                        var blast_index: i64 = 0;
                        while blast_index < ENEMY_COUNT {
                            if w.enemy_alive[blast_index] {
                                let {
                                    blast_dx: f64 = w.enemy_x[blast_index] - w.bullet_x[bullet_step],
                                    blast_dy: f64 = w.enemy_y[blast_index] - w.bullet_y[bullet_step]
                                };
                                if blast_dx * blast_dx + blast_dy * blast_dy < BLAST_RADIUS * BLAST_RADIUS {
                                    w.enemy_health[blast_index] -= w.bullet_damage[bullet_step] / 2;
                                    w.enemy_flash[blast_index] = 0.16;
                                    if w.enemy_health[blast_index] <= 0 {
                                        w |> defeat_enemy(app, blast_index);
                                    }
                                }
                            }
                            blast_index += 1;
                        }
                        var blast_spark: i64 = 0;
                        while blast_spark < 10 {
                            let {
                                blast_slot: i64 = (bullet_step * 10 + blast_spark) % PARTICLE_COUNT,
                                blast_angle: f64 = 6.283185307179586 * blast_spark as f64 / 10.0
                            };
                            w.particle_x[blast_slot] = w.bullet_x[bullet_step];
                            w.particle_y[blast_slot] = w.bullet_y[bullet_step];
                            w.particle_vx[blast_slot] = (blast_angle |> cos()) * 210.0;
                            w.particle_vy[blast_slot] = (blast_angle |> sin()) * 210.0;
                            w.particle_life[blast_slot] = 0.4;
                            w.particle_tint[blast_slot] = 255 |> rgb(150, 90);
                            blast_spark += 1;
                        }
                    }
                }
            }
        }
        bullet_step += 1;
    }

    // Enemy bullets: ricochets bounce once, hits cost a life.
    var eb_step: i64 = 0;
    while eb_step < EBULLET_COUNT {
        if w.eb_life[eb_step] > 0.0 {
            w.eb_life[eb_step] -= app.dt;
            w.eb_x[eb_step] += w.eb_vx[eb_step] * app.dt;
            w.eb_y[eb_step] += w.eb_vy[eb_step] * app.dt;
            if w.eb_life[eb_step] <= 0.0 {
                w.eb_life[eb_step] = 0.0
            } else {
                if w.eb_x[eb_step] < 10.0 || w.eb_x[eb_step] > (WIDTH - 10) as f64 {
                    if w.eb_bounce[eb_step] > 0 {
                        w.eb_vx[eb_step] = -w.eb_vx[eb_step];
                        w.eb_bounce[eb_step] -= 1;
                        w.eb_x[eb_step] = w.eb_x[eb_step] |> clamp_f64(10.0, (WIDTH - 10) as f64);
                    } else {
                        w.eb_life[eb_step] = 0.0
                    }
                }
                if w.eb_y[eb_step] < 10.0 || w.eb_y[eb_step] > (HEIGHT - 10) as f64 {
                    if w.eb_bounce[eb_step] > 0 {
                        w.eb_vy[eb_step] = -w.eb_vy[eb_step];
                        w.eb_bounce[eb_step] -= 1;
                        w.eb_y[eb_step] = w.eb_y[eb_step] |> clamp_f64(10.0, (HEIGHT - 10) as f64);
                    } else {
                        w.eb_life[eb_step] = 0.0
                    }
                }
                if w.eb_life[eb_step] > 0.0 {
                    let {
                        eb_dx: f64 = w.player_x - w.eb_x[eb_step],
                        eb_dy: f64 = w.player_y - w.eb_y[eb_step]
                    };
                    if eb_dx * eb_dx + eb_dy * eb_dy < 19.0 * 19.0 && w.invulnerable <= 0.0 {
                        w.invulnerable = w |> invulnerable_time();
                        w.lives -= 1;
                        w.eb_life[eb_step] = 0.0;
                        audio::sfx(app, audio::PLAYER_HIT);
                    }
                }
            }
        }
        eb_step += 1;
    }

    // Contact only costs a life; the temporary invulnerability handles the
    // overlap. Enemies are never pushed away or consumed by the touch.
    var touch_index: i64 = 0;
    while touch_index < ENEMY_COUNT {
        if w.enemy_alive[touch_index] {
            let {
                touch_dx: f64 = w.enemy_x[touch_index] - w.player_x,
                touch_dy: f64 = w.enemy_y[touch_index] - w.player_y,
                touch_distance: f64 = touch_dx * touch_dx + touch_dy * touch_dy |> sqrt()
            };
            if touch_distance > 0.001 && touch_distance < 16.0 + enemy_radius_for(w.enemy_kind[touch_index]) as f64 {
                if w.invulnerable <= 0.0 {
                    w.invulnerable = w |> invulnerable_time();
                    w.lives -= 1;
                    audio::sfx(app, audio::PLAYER_HIT);
                }
            }
        }
        touch_index += 1;
    }
}

// A charged enemy jumps to up to two nearby enemies after a short delay; the
// ones it catches become charged too, so the bolt walks through a crowd.
pub fn update_shock(w: &mut World, app: &mut App) {
    var index: i64 = 0;
    while index < ENEMY_COUNT {
        if w.enemy_alive[index] && w.enemy_charge[index] > 0.0 {
            w.enemy_charge[index] -= app.dt;
            if w.enemy_charge[index] <= 0.0 {
                w.enemy_charge[index] = 0.0
            } else if !w.enemy_shock_jumped[index] {
                w.enemy_shock_jumped[index] = true;
                var {jumps: i64 = 0, probe: i64 = 0};
                while probe < ENEMY_COUNT && jumps < 2 {
                    if probe != index && w.enemy_alive[probe] && w.enemy_charge[probe] <= 0.0 {
                        let {
                            shock_dx: f64 = w.enemy_x[probe] - w.enemy_x[index],
                            shock_dy: f64 = w.enemy_y[probe] - w.enemy_y[index]
                        };
                        if shock_dx * shock_dx + shock_dy * shock_dy < SHOCK_RANGE * SHOCK_RANGE {
                            w.enemy_charge[probe] = SHOCK_CHARGE_TIME;
                            w.enemy_shock_jumped[probe] = false;
                            w.enemy_health[probe] -= SHOCK_CHAIN_DAMAGE;
                            w.enemy_flash[probe] = 0.12;
                            jumps += 1;
                            if w.enemy_health[probe] <= 0 {
                                w |> defeat_enemy(app, probe);
                            }
                        }
                    }
                    probe += 1;
                }
            }
        }
        index += 1;
    }
}
