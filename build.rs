// SQLx tracks changes to existing migration files. Also rebuild the embedded
// migrator whenever a new file is added to the directory.
fn main() {
    println!("cargo:rerun-if-changed=migrations");
}
