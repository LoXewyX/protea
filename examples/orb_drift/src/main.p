// Orb Drift — a small arcade game built on the game module.
//
//   cd examples/orb_drift && ../../protea.py build --release
//   ./target/release/orb_drift
//
// WASD or the arrow keys move, the mouse highlights orbs and buttons, a mouse
// click emits a pulse that collects nearby orbs, P pauses, Escape goes back to
// the menu, and the window manager button quits. Sound effects are synthesized
// at runtime and played through std::io's ALSA PCM output; when no audio device
// is free the game simply runs silent.
//
// The demo exercises the engine: scenes with fades, keyboard and mouse input,
// hover state, the bitmap font, colored primitives, particles, and audio.

use std::array;
use std::gfx;
use std::math;
use std::random;
use game;
use orb_drift::config;

// Scene ids mirrored from the engine.
const SCENE_MENU: i64 = 0;
const SCENE_PLAY: i64 = 1;
const SCENE_OVER: i64 = 3;

const PARTICLE_COUNT: i64 = 28;

// A twinkling star field, drawn behind every scene.
fn draw_stars(app: &mut App, star_x: &f64[], star_y: &f64[], star_phase: &f64[]) {
    var index: i64 = 0;
    while index < len(*star_x) {
        let twinkle: f64 = 0.55 + 0.45 * math::sin(app.time * 1.7 + (*star_phase)[index]);
        let shade: i64 = (90.0 * twinkle) as i64;
        let color: u32 = gfx::rgb(shade, shade + 18, shade + 46);
        let size: i64 = 1 + (((*star_phase)[index] as i64) & 1);
        game::fill_rect(app, (*star_x)[index] as i64, (*star_y)[index] as i64, size, size, color);
        index += 1;
    }
}

fn rand_float(state: &mut u64, bound: i64) -> f64 {
    random::next_range(state, bound) as f64
}

fn orb_color(kind: i64) -> u32 {
    if kind == 0 {
        ret gfx::rgb(80, 235, 245);
    }
    if kind == 1 {
        ret gfx::rgb(255, 110, 210);
    }
    gfx::rgb(255, 210, 90)
}

fn main() -> error? {
    var app: App = game::empty_app();
    let failure: error? = game::open(&mut app, 720, 520, "Protea Orb Drift");
    if failure != null {
        ret failure;
    }

    let width: i64 = 720;
    let height: i64 = 520;
    let orb_count: i64 = config::orb_count();
    let star_count: i64 = config::star_count();
    let player_speed: f64 = config::player_speed();

    var rng: u64 = random::seed_from_time();
    var best: i64 = 0;
    var score: i64 = 0;
    var survived: f64 = 0.0;

    var player_x: f64 = 360.0;
    var player_y: f64 = 300.0;
    var velocity_x: f64 = 0.0;
    var velocity_y: f64 = 0.0;
    var hazard_x: f64 = 80.0;
    var hazard_y: f64 = 80.0;
    var paused: bool = false;
    var over_reason: i64 = 0;
    // 0 = caught, 1 = survived the clock
    var cooldown: f64 = 0.0;
    var pulse_x: f64 = 0.0;
    var pulse_y: f64 = 0.0;
    var pulse_life: f64 = 0.0;
    var hover_orb: i64 = -1;
    var menu_hot: i64 = -1;

    // Orbs.
    var orb_x: f64[] = array::new<f64>(orb_count);
    var orb_y: f64[] = array::new<f64>(orb_count);
    var orb_phase: f64[] = array::new<f64>(orb_count);
    var orb_kind: i64[] = array::new<i64>(orb_count);
    var orb_index: i64 = 0;
    while orb_index < orb_count {
        orb_x.push(70.0 + rand_float(&mut rng, 580));
        orb_y.push(70.0 + rand_float(&mut rng, 390));
        orb_phase.push(rand_float(&mut rng, 628) / 100.0);
        orb_kind.push(random::next_range(&mut rng, 3));
        orb_index += 1;
    }

    // Particles: parallel arrays keep the state cheap and allocation-free.
    var particle_x: f64[] = array::new<f64>(PARTICLE_COUNT);
    var particle_y: f64[] = array::new<f64>(PARTICLE_COUNT);
    var particle_vx: f64[] = array::new<f64>(PARTICLE_COUNT);
    var particle_vy: f64[] = array::new<f64>(PARTICLE_COUNT);
    var particle_life: f64[] = array::new<f64>(PARTICLE_COUNT);
    var particle_kind: i64[] = array::new<i64>(PARTICLE_COUNT);
    var particle_index: i64 = 0;
    while particle_index < PARTICLE_COUNT {
        particle_x.push(0.0);
        particle_y.push(0.0);
        particle_vx.push(0.0);
        particle_vy.push(0.0);
        particle_life.push(0.0);
        particle_kind.push(0);
        particle_index += 1;
    }

    // Stars.
    var star_x: f64[] = array::new<f64>(star_count);
    var star_y: f64[] = array::new<f64>(star_count);
    var star_phase: f64[] = array::new<f64>(star_count);
    var star_index: i64 = 0;
    while star_index < star_count {
        star_x.push(rand_float(&mut rng, width) as f64);
        star_y.push(rand_float(&mut rng, height) as f64);
        star_phase.push(rand_float(&mut rng, 628) / 100.0);
        star_index += 1;
    }

    while game::running(&app) {
        game::begin_frame(&mut app);

        // --- Scene entry ---------------------------------------------------
        if app.scene_changed {
            if app.scene == SCENE_PLAY {
                score = 0;
                survived = 0.0;
                player_x = 360.0;
                player_y = 300.0;
                velocity_x = 0.0;
                velocity_y = 0.0;
                hazard_x = 80.0;
                hazard_y = 80.0;
                paused = false;
                cooldown = 0.0;
                pulse_life = 0.0;
                hover_orb = -1;
                var reset_index: i64 = 0;
                while reset_index < orb_count {
                    orb_x[reset_index] = 70.0 + rand_float(&mut rng, 580);
                    orb_y[reset_index] = 70.0 + rand_float(&mut rng, 390);
                    orb_phase[reset_index] = rand_float(&mut rng, 628) / 100.0;
                    orb_kind[reset_index] = random::next_range(&mut rng, 3);
                    reset_index += 1;
                }
                var clear_index: i64 = 0;
                while clear_index < PARTICLE_COUNT {
                    particle_life[clear_index] = 0.0;
                    clear_index += 1;
                }
                game::beep(&mut app, 660.0, 80, 4200);
            } else if app.scene == SCENE_OVER {
                if score > best {
                    best = score;
                }
                game::beep(&mut app, 180.0, 140, 4200);
            }
        }

        // --- Menu -----------------------------------------------------------
        if app.scene == SCENE_MENU {
            game::gradient(&mut app, gfx::rgb(8, 10, 30), gfx::rgb(22, 12, 46));
            draw_stars(&mut app, &star_x, &star_y, &star_phase);

            var title_bob: i64 = (math::sin(app.time * 1.4) * 6.0) as i64;
            game::text_size(&mut app, 5);
            let glow: u32 = gfx::rgb(22, 40, 90);
            game::text_centered(&mut app, 360, 92 + title_bob + 3, "ORB DRIFT", glow);
            game::text_centered(&mut app, 360, 92 + title_bob, "ORB DRIFT", gfx::rgb(96, 240, 250));
            game::text_size(&mut app, 1);
            game::text_centered(&mut app,
                360,
                160,
                "A PROTEA 2D ENGINE DEMO",
                gfx::rgb(150, 170, 220))
            game::line(&mut app, 250, 180, 470, 180, gfx::rgb(60, 110, 180));

            game::text_size(&mut app, 2);
            var start_hit: bool = game::button(&mut app, 260, 250, 200, "START");
            var quit_hit: bool = game::button(&mut app, 260, 300, 200, "QUIT");

            var hot_now: i64 = -1;
            if game::hovered(&app, 260, 250, 200, 36) {
                hot_now = 0;
            } else if game::hovered(&app, 260, 300, 200, 36) {
                hot_now = 1;
            }
            if hot_now != menu_hot && hot_now >= 0 {
                game::beep(&mut app, 880.0, 24, 1600);
            }
            menu_hot = hot_now;

            game::text_size(&mut app, 1);
            game::text_centered(&mut app, 360, 380, "WASD / ARROWS MOVE", gfx::rgb(130, 150, 190));
            game::text_centered(&mut app,
                360,
                400,
                "MOUSE CLICK PULSE   P PAUSE",
                gfx::rgb(130, 150, 190))
            game::text_centered(&mut app,
                360,
                430,
                "COLLECT ORBS - AVOID THE RED TRACER",
                gfx::rgb(100, 120, 160))
            game::number(&mut app, 500, 470, best, gfx::rgb(255, 220, 120), 1);
            game::text(&mut app, 400, 470, "BEST", gfx::rgb(150, 150, 170));

            if start_hit || game::just_pressed(&app, game::ACTION_ACCEPT) {
                game::beep(&mut app, 520.0, 70, 3600);
                game::go_to(&mut app, SCENE_PLAY);
            }
            if quit_hit || game::just_pressed(&app, game::ACTION_QUIT) {
                app.running = false;
            }
        }

        // --- Playing --------------------------------------------------------
        if app.scene == SCENE_PLAY {
            if game::just_pressed(&app, game::ACTION_PAUSE) {
                paused = !paused;
                if !paused {
                    game::beep(&mut app, 620.0, 35, 2200);
                }
            }

            if !paused && app.transition == 0.0 {
                survived += app.dt;
                if cooldown > 0.0 {
                    cooldown -= app.dt;
                }
                if pulse_life > 0.0 {
                    pulse_life -= app.dt;
                }

                // Movement: accelerate towards the pressed direction.
                var dir_x: f64 = 0.0;
                var dir_y: f64 = 0.0;
                if game::down(&app, game::ACTION_LEFT) {
                    dir_x -= 1.0;
                }
                if game::down(&app, game::ACTION_RIGHT) {
                    dir_x += 1.0;
                }
                if game::down(&app, game::ACTION_UP) {
                    dir_y -= 1.0;
                }
                if game::down(&app, game::ACTION_DOWN) {
                    dir_y += 1.0;
                }
                if dir_x != 0.0 && dir_y != 0.0 {
                    dir_x *= 0.7071;
                    dir_y *= 0.7071;
                }
                let blend: f64 = math::clamp_f64(app.dt * 12.0, 0.0, 1.0);
                velocity_x += (dir_x * player_speed - velocity_x) * blend;
                velocity_y += (dir_y * player_speed - velocity_y) * blend;
                player_x += velocity_x * app.dt;
                player_y += velocity_y * app.dt;
                player_x = math::clamp_f64(player_x, 26.0, (width - 26) as f64);
                player_y = math::clamp_f64(player_y, 26.0, (height - 26) as f64);

                // The tracer accelerates over time.
                var tracer_speed: f64 = 58.0 + survived * 2.4;
                if tracer_speed > 165.0 {
                    tracer_speed = 165.0;
                }
                let hazard_dx: f64 = player_x - hazard_x;
                let hazard_dy: f64 = player_y - hazard_y;
                let hazard_distance: f64 = math::sqrt(hazard_dx * hazard_dx + hazard_dy * hazard_dy);
                if hazard_distance > 0.001 {
                    hazard_x += hazard_dx / hazard_distance * tracer_speed * app.dt;
                    hazard_y += hazard_dy / hazard_distance * tracer_speed * app.dt;
                }

                // Mouse pulse.
                if app.input.clicked && cooldown <= 0.0 && app.input.inside {
                    cooldown = 0.45;
                    pulse_x = app.input.mouse_x as f64;
                    pulse_y = app.input.mouse_y as f64;
                    pulse_life = 0.45;
                    game::beep(&mut app, 760.0, 70, 3200);
                    var pulse_index: i64 = 0;
                    while pulse_index < orb_count {
                        let orb_dx: f64 = orb_x[pulse_index] - pulse_x;
                        let orb_dy: f64 = orb_y[pulse_index] - pulse_y;
                        let orb_distance: f64 = math::sqrt(orb_dx * orb_dx + orb_dy * orb_dy);
                        if orb_distance < 105.0 {
                            score += 10;
                            orb_x[pulse_index] = 70.0 + rand_float(&mut rng, 580);
                            orb_y[pulse_index] = 70.0 + rand_float(&mut rng, 390);
                            orb_kind[pulse_index] = random::next_range(&mut rng, 3);
                        }
                        pulse_index += 1;
                    }
                    // The pulse pushes the tracer away, buying a moment.
                    hazard_x += (hazard_x - pulse_x) * 0.28;
                    hazard_y += (hazard_y - pulse_y) * 0.28;
                }

                // Orb collection and hover feedback.
                hover_orb = -1;
                var collect_index: i64 = 0;
                while collect_index < orb_count {
                    let collect_dx: f64 = orb_x[collect_index] - player_x;
                    let collect_dy: f64 = orb_y[collect_index] - player_y;
                    let collect_distance: f64 = math::sqrt(collect_dx * collect_dx + collect_dy * collect_dy);
                    if collect_distance < 26.0 {
                        score += 10;
                        let pickup_kind: i64 = orb_kind[collect_index];
                        orb_x[collect_index] = 70.0 + rand_float(&mut rng, 580);
                        orb_y[collect_index] = 70.0 + rand_float(&mut rng, 390);
                        orb_phase[collect_index] = rand_float(&mut rng, 628) / 100.0;
                        orb_kind[collect_index] = random::next_range(&mut rng, 3);
                        var pickup_frequency: f64 = 520.0 + (score % 400) as f64;
                        game::beep(&mut app, pickup_frequency, 45, 3400);
                        // Particle burst.
                        var burst: i64 = 0;
                        while burst < 6 {
                            let slot: i64 = (collect_index * 6 + burst) % PARTICLE_COUNT;
                            let angle: f64 = 6.283185307179586 * (burst as f64) / 6.0;
                            particle_x[slot] = orb_x[collect_index];
                            particle_y[slot] = orb_y[collect_index];
                            particle_vx[slot] = math::cos(angle) * 130.0;
                            particle_vy[slot] = math::sin(angle) * 130.0;
                            particle_life[slot] = 0.5;
                            particle_kind[slot] = pickup_kind;
                            burst += 1;
                        }
                    } else if game::hovered(&app,
                        (orb_x[collect_index] as i64) - 16,
                        (orb_y[collect_index] as i64) - 16,
                        32,
                        32) {
                        hover_orb = collect_index;
                    }
                    collect_index += 1;
                }
                if hover_orb >= 0 {
                    // Only chirp when the hovered orb changes.
                    if hover_orb != menu_hot {
                        game::beep(&mut app, 1180.0, 18, 900);
                        menu_hot = hover_orb;
                    }
                } else {
                    menu_hot = -2;
                }

                // Particles.
                var particle_step: i64 = 0;
                while particle_step < PARTICLE_COUNT {
                    if particle_life[particle_step] > 0.0 {
                        particle_life[particle_step] -= app.dt;
                        particle_x[particle_step] += particle_vx[particle_step] * app.dt;
                        particle_y[particle_step] += particle_vy[particle_step] * app.dt;
                        particle_vx[particle_step] *= 0.96;
                        particle_vy[particle_step] *= 0.96;
                    }
                    particle_step += 1;
                }

                // Collision with the tracer ends the run.
                let hit_dx: f64 = hazard_x - player_x;
                let hit_dy: f64 = hazard_y - player_y;
                let hit_distance: f64 = math::sqrt(hit_dx * hit_dx + hit_dy * hit_dy);
                if hit_distance < 23.0 {
                    over_reason = 0;
                    if score > best {
                        best = score;
                    }
                    game::go_to(&mut app, SCENE_OVER);
                }
                if survived > 45.0 {
                    over_reason = 1;
                    if score > best {
                        best = score;
                    }
                    game::go_to(&mut app, SCENE_OVER);
                }
            }

            // --- Playing draw ----------------------------------------------
            game::gradient(&mut app, gfx::rgb(6, 9, 26), gfx::rgb(16, 14, 44));
            draw_stars(&mut app, &star_x, &star_y, &star_phase);
            // Subtle grid.
            var grid_x: i64 = 0;
            while grid_x <= width {
                game::line(&mut app, grid_x, 0, grid_x, height, gfx::rgb(14, 20, 44));
                grid_x += 80;
            }
            var grid_y: i64 = 0;
            while grid_y <= height {
                game::line(&mut app, 0, grid_y, width, grid_y, gfx::rgb(14, 20, 44));
                grid_y += 80;
            }

            // Orbs with glow and hover ring.
            var draw_orb: i64 = 0;
            while draw_orb < orb_count {
                let bob: f64 = math::sin(app.time * 2.2 + orb_phase[draw_orb]) * 4.0;
                let draw_x: i64 = orb_x[draw_orb] as i64;
                let draw_y: i64 = (orb_y[draw_orb] + bob) as i64;
                let color: u32 = orb_color(orb_kind[draw_orb]);
                game::fill_circle(&mut app,
                    draw_x,
                    draw_y,
                    15,
                    gfx::mix(color, gfx::rgb(0, 0, 0), 0.62))
                game::fill_circle(&mut app, draw_x, draw_y, 9, color);
                game::fill_circle(&mut app, draw_x, draw_y, 3, gfx::rgb(255, 255, 255));
                if draw_orb == hover_orb {
                    let hover_ring: i64 = 19 + (math::sin(app.time * 8.0) * 2.0) as i64;
                    game::circle(&mut app, draw_x, draw_y, hover_ring, gfx::rgb(255, 255, 255));
                    game::text_size(&mut app, 1);
                    game::text(&mut app, draw_x - 8, draw_y - 34, "+10", gfx::rgb(255, 255, 255));
                }
                draw_orb += 1;
            }

            // Particles.
            var draw_particle: i64 = 0;
            while draw_particle < PARTICLE_COUNT {
                if particle_life[draw_particle] > 0.0 {
                    let fade: f64 = math::clamp_f64(particle_life[draw_particle] * 2.0, 0.0, 1.0);
                    let pcolor: u32 = gfx::mix(gfx::rgb(3, 4, 14),
                        orb_color(particle_kind[draw_particle]),
                        fade)
                    game::fill_rect(&mut app,
                        particle_x[draw_particle] as i64,
                        particle_y[draw_particle] as i64,
                        3,
                        3,
                        pcolor)
                }
                draw_particle += 1;
            }

            // Pulse ring.
            if pulse_life > 0.0 {
                let ring: i64 = ((1.0 - pulse_life / 0.45) * 110.0) as i64;
                game::circle(&mut app,
                    pulse_x as i64,
                    pulse_y as i64,
                    ring,
                    gfx::rgb(120, 220, 255))
                game::circle(&mut app,
                    pulse_x as i64,
                    pulse_y as i64,
                    ring + 2,
                    gfx::rgb(40, 90, 140))
            }

            // Player trail and body.
            var trail: i64 = 1;
            while trail <= 4 {
                let back_x: i64 = (player_x - velocity_x * 0.012 * (trail as f64)) as i64;
                let back_y: i64 = (player_y - velocity_y * 0.012 * (trail as f64)) as i64;
                let shade: u32 = gfx::mix(gfx::rgb(6, 9, 26),
                    gfx::rgb(60, 200, 210),
                    0.32 / (trail as f64))
                game::fill_circle(&mut app, back_x, back_y, 13 - trail, shade);
                trail += 1;
            }
            game::fill_circle(&mut app, player_x as i64, player_y as i64, 16, gfx::rgb(20, 80, 50));
            game::fill_circle(&mut app,
                player_x as i64,
                player_y as i64,
                12,
                gfx::rgb(90, 245, 170))
            game::fill_circle(&mut app,
                player_x as i64,
                player_y as i64,
                5,
                gfx::rgb(255, 255, 255))
            game::circle(&mut app, player_x as i64, player_y as i64, 18, gfx::rgb(200, 255, 220));
            game::line(&mut app,
                player_x as i64,
                player_y as i64,
                (player_x - velocity_x * 0.05) as i64,
                (player_y - velocity_y * 0.05) as i64,
                gfx::rgb(40, 140, 90))

            // Tracer.
            let tracer_pulse: f64 = 15.0 + math::sin(app.time * 7.0) * 2.0;
            game::fill_circle(&mut app,
                hazard_x as i64,
                hazard_y as i64,
                tracer_pulse as i64 + 7,
                gfx::rgb(70, 12, 26))
            game::fill_circle(&mut app,
                hazard_x as i64,
                hazard_y as i64,
                tracer_pulse as i64,
                gfx::rgb(235, 50, 70))
            game::fill_circle(&mut app,
                hazard_x as i64,
                hazard_y as i64,
                4,
                gfx::rgb(255, 210, 210))

            // HUD.
            game::text_size(&mut app, 1);
            game::text(&mut app, 20, 18, "SCORE", gfx::rgb(140, 160, 200));
            game::number(&mut app, 20, 32, score, gfx::rgb(255, 255, 255), 2);
            game::text(&mut app, 580, 18, "TIME", gfx::rgb(140, 160, 200));
            game::number(&mut app, 580, 32, survived as i64, gfx::rgb(255, 255, 255), 2);
            game::text(&mut app, 320, 18, "BEST", gfx::rgb(140, 160, 200));
            game::number(&mut app, 320, 32, best, gfx::rgb(255, 220, 120), 2);

            if paused {
                game::overlay(&mut app, gfx::rgb(4, 6, 18), 40);
                game::text_size(&mut app, 4);
                game::text_centered(&mut app, 360, 220, "PAUSED", gfx::rgb(120, 230, 245));
                game::text_size(&mut app, 1);
                game::text_centered(&mut app,
                    360,
                    275,
                    "P TO RESUME   ESC TO MENU",
                    gfx::rgb(180, 190, 220))
            }

            if game::just_pressed(&app, game::ACTION_CANCEL) {
                game::go_to(&mut app, SCENE_MENU);
            }
        }

        // --- Game over ------------------------------------------------------
        if app.scene == SCENE_OVER {
            game::gradient(&mut app, gfx::rgb(16, 6, 18), gfx::rgb(30, 8, 22));
            draw_stars(&mut app, &star_x, &star_y, &star_phase);

            var over_title: u32 = gfx::rgb(255, 90, 110);
            if over_reason == 1 {
                over_title = gfx::rgb(120, 240, 180);
            }
            game::text_size(&mut app, 4);
            if over_reason == 1 {
                game::text_centered(&mut app, 360, 110, "SURVIVED", over_title);
            } else {
                game::text_centered(&mut app, 360, 110, "CAUGHT", over_title);
            }
            game::text_size(&mut app, 1);
            game::text_centered(&mut app, 360, 170, "SCORE", gfx::rgb(160, 170, 200));
            game::text_size(&mut app, 3);
            game::text_centered(&mut app, 360, 188, "0000000000", gfx::rgb(20, 20, 30));
            // Draw the score centered by hand to avoid formatting a string.
            let score_width: i64 = game::number_width(score, 3);
            game::number(&mut app, 360 - score_width / 2, 188, score, gfx::rgb(255, 255, 255), 3);
            game::text_size(&mut app, 1);
            game::text_centered(&mut app, 360, 228, "BEST", gfx::rgb(160, 170, 200));
            game::text_size(&mut app, 2);
            let best_width: i64 = game::number_width(best, 2);
            game::number(&mut app, 360 - best_width / 2, 246, best, gfx::rgb(255, 215, 120), 2);

            game::text_size(&mut app, 2);
            var retry_hit: bool = game::button(&mut app, 170, 320, 170, "RETRY");
            var menu_hit: bool = game::button(&mut app, 380, 320, 170, "MENU");

            var over_hot: i64 = -1;
            if game::hovered(&app, 170, 320, 170, 36) {
                over_hot = 0;
            } else if game::hovered(&app, 380, 320, 170, 36) {
                over_hot = 1;
            }
            if over_hot != menu_hot && over_hot >= 0 {
                game::beep(&mut app, 940.0, 22, 1500);
            }
            menu_hot = over_hot;

            game::text_size(&mut app, 1);
            game::text_centered(&mut app,
                360,
                390,
                "R RETRY   M MENU   ESC QUIT",
                gfx::rgb(140, 150, 180))

            if retry_hit || game::just_pressed(&app, game::ACTION_RETRY) {
                game::go_to(&mut app, SCENE_PLAY);
            }
            if menu_hit || game::just_pressed(&app, game::ACTION_MENU) {
                game::go_to(&mut app, SCENE_MENU);
            }
            if game::just_pressed(&app, game::ACTION_CANCEL) {
                game::go_to(&mut app, SCENE_MENU);
            }
        }

        // Global shortcuts.
        if game::just_pressed(&app, game::ACTION_QUIT) && app.scene == SCENE_PLAY {
            app.running = false;
        }

        game::end_frame(&mut app);
    }

    // The engine hands back the X11 connection, keymap and audio device.
    // Scope-owned dynamic arrays are released by the compiler at `ret`.
    game::close(&mut app);
}
