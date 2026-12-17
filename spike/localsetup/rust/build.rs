use std::env;
use std::process::Command;

fn main() {
    let output = Command::new(env::var_os("RUSTC").unwrap())
        .arg("--version")
        .output()
        .unwrap();
    println!(
        "cargo::rustc-env=CF_RUSTC_VERSION={}",
        String::from_utf8(output.stdout).unwrap().trim()
    );
    println!("cargo::rerun-if-changed=build.rs");
}
