// Starter template for a Protea game.
//
// Copy this file into your project next to a Protea.toml like:
//
//   [package]
//   name = "my_game"
//   main = "game.p"
//
//   [build]
//   std-path = "path/to/protea/stdlib"
//
// The engine owns the window, the frame loop, input, fades and audio. This
// template only keeps the game state and rules. All tunables live in the
// constants below; skinning buttons is a matter of changing app.button_style.

use game::{App, Button, DEFAULT_FPS_CAP, empty_app, SCENE_MENU, SCENE_PLAY, ACTION_CANCEL};

const WINDOW_WIDTH: i64 = 640;
const WINDOW_HEIGHT: i64 = 400;

const BACKGROUND: u32 = 0x0c0e1c;
const TEXT_COLOR: u32 = 0xffffff;
const MUTED_COLOR: u32 = 0x8c96b4;
const PLAYER_COLOR: u32 = 0x5aebbe;

const PLAYER_RADIUS: i64 = 16;
const HOVER_RADIUS: i64 = 22;
const PLAYER_SPEED: f64 = 240.0;
const START_X: f64 = 320.0;
const START_Y: f64 = 200.0;

const MENU_TITLE_Y: i64 = 120;
const MENU_HINT_Y: i64 = 160;
const MENU_BUTTON_Y: i64 = 220;
const HUD_X: i64 = 20;
const HUD_LABEL_Y: i64 = 20;
const HUD_SCORE_Y: i64 = 36;

const START_FREQUENCY: f64 = 660.0;
const START_MS: i64 = 60;
const START_VOLUME: i64 = 1800;
const HIT_FREQUENCY: f64 = 880.0;
const HIT_MS: i64 = 35;
const HIT_VOLUME: i64 = 1400;

// Inline helper so resetting a run is one call and adds no call overhead.
@inline
fn reset_run(player_x: &mut f64, player_y: &mut f64, score: &mut i64) {
    *player_x = START_X;
    *player_y = START_Y;
    *score = 0;
}

fn main() -> error? {
    var app: App = empty_app();
    app.set_fps_cap(DEFAULT_FPS_CAP);
    let failure: error? = app.open(WINDOW_WIDTH, WINDOW_HEIGHT, "My Game");
    if failure != null {
        ret failure
    }

    var {player_x: f64 = START_X, player_y: f64 = START_Y, score: i64 = 0};

    while app.is_running() {
        app.begin_frame();

        if app.scene_changed && app.scene == SCENE_PLAY {
            reset_run(&mut player_x, &mut player_y, &mut score);
        }

        if app.scene == SCENE_MENU {
            app.{
                clear(BACKGROUND);
                text_size(2);
                text_centered(WINDOW_WIDTH / 2, MENU_TITLE_Y, "MY GAME", TEXT_COLOR);
                text_size(1);
                text_centered(WINDOW_WIDTH / 2, MENU_HINT_Y, "WASD TO MOVE", MUTED_COLOR);
            }
            let start: Button = app.button(WINDOW_WIDTH / 2, MENU_BUTTON_Y, "START");
            if start.clicked {
                app.{
                    go_to(SCENE_PLAY);
                    beep(START_FREQUENCY, START_MS, START_VOLUME);
                }
            }
        } else {
            app.{
                move_with_input(&mut player_x, &mut player_y, PLAYER_SPEED);
                clear(BACKGROUND);
            }

            let half: i64 = PLAYER_RADIUS;
            let hot: bool = app.hovered(player_x as i64 - half,
                player_y as i64 - half,
                PLAYER_RADIUS * 2,
                PLAYER_RADIUS * 2);
            if hot {
                app.circle(player_x as i64, player_y as i64, HOVER_RADIUS, TEXT_COLOR);
                if app.input.clicked {
                    score += 1;
                    app.beep(HIT_FREQUENCY, HIT_MS, HIT_VOLUME);
                }
            }
            app.{
                fill_circle(player_x as i64, player_y as i64, PLAYER_RADIUS, PLAYER_COLOR);
                text(HUD_X, HUD_LABEL_Y, "SCORE", MUTED_COLOR);
                number(HUD_X, HUD_SCORE_Y, score, TEXT_COLOR, 2);
            }
            if app.just_pressed(ACTION_CANCEL) {
                app.go_to(SCENE_MENU);
            }
        }

        app.end_frame();
    }

    app.close();
}
