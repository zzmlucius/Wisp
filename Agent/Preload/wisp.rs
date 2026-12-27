// SPDX-License-Identifier: GPL-2.0
// Preparation reports readiness first; only the private activation command permits attachment.
// Control socket inherited as stdin. No public socket, pinning or reuse.
use std::io::{self, Read, Write};
use std::os::fd::AsFd;
use std::os::unix::net::UnixStream;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

pub fn wait(
    init: Instant,
    load: Instant,
    arena: Instant,
    shutdown: &AtomicBool,
) -> io::Result<Option<UnixStream>> {
    let fd = io::stdin().as_fd().try_clone_to_owned()?;
    let mut peer = UnixStream::from(fd);
    peer.set_read_timeout(Some(Duration::from_secs(600)))?;
    writeln!(
        peer,
        "READY {} {} {}",
        (load - init).as_micros(),
        (arena - load).as_micros(),
        arena.elapsed().as_micros()
    )?;
    if let Err(err) = authorize(&mut peer, shutdown) {
        return match err.kind() {
            io::ErrorKind::UnexpectedEof | io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock => Ok(None),
            _ => Err(err),
        };
    }
    peer.set_read_timeout(None)?;
    Ok(Some(peer))
}

fn authorize(peer: &mut UnixStream, shutdown: &AtomicBool) -> io::Result<()> {
    let mut cmd = [0];
    peer.read_exact(&mut cmd)?;
    if cmd != [b'A'] || shutdown.load(Ordering::Relaxed) {
        return Err(io::Error::other("Wisp activation cancelled"));
    }
    Ok(())
}

pub fn attached(mut peer: UnixStream, start: Instant, shutdown: Arc<AtomicBool>) -> io::Result<()> {
    writeln!(peer, "ATTACHED {}", start.elapsed().as_micros())?;
    // Losing the supervisor stops even an already attached instance.
    std::thread::Builder::new().name("wisp-control".into()).spawn(move || {
        let _ = peer.read_exact(&mut [0]);
        shutdown.store(true, Ordering::Relaxed);
    })?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_explicit_activation() {
        for (msg, cancelled, allowed) in [
            ("", false, false), ("X", false, false), ("A", true, false), ("A", false, true),
        ] {
            let (mut client, mut server) = UnixStream::pair().unwrap();
            client.write_all(msg.as_bytes()).unwrap();
            drop(client);
            assert_eq!(authorize(&mut server, &AtomicBool::new(cancelled)).is_ok(), allowed);
        }
    }

    #[test]
    fn loss_of_controller_requests_shutdown() {
        let (mut client, server) = UnixStream::pair().unwrap();
        let flag = Arc::new(AtomicBool::new(false));
        attached(server, Instant::now(), flag.clone()).unwrap();
        let mut ack = [0; 9];
        client.read_exact(&mut ack).unwrap();
        assert_eq!(&ack, b"ATTACHED ");
        drop(client);
        for _ in 0..100 {
            if flag.load(Ordering::Relaxed) {
                return;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        panic!("no shutdown");
    }
}
