// Rust side of the HTTP throughput comparison: actix-web, the fastest
// mainstream Rust web framework, returning the same body as the Protea server.
use actix_web::{web, App, HttpResponse, HttpServer};

async fn hello() -> HttpResponse {
    HttpResponse::Ok().body("Hello, World!")
}

#[actix_web::main]
async fn main() -> std::io::Result<()> {
    let port: u16 = std::env::var("ACTIX_PORT")
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(8081);
    let workers: usize = std::env::var("ACTIX_WORKERS")
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(0);

    let mut server = HttpServer::new(|| App::new().route("/", web::get().to(hello)));
    if workers > 0 {
        server = server.workers(workers);
    }
    server.bind(("127.0.0.1", port))?.run().await
}
