use std::env;
use std::ffi::OsStr;
use std::fs::OpenOptions;
use std::io::{self, Write};
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::{Command, Output, Stdio};
use std::thread;
use std::time::Duration;

const UNKNOWN: &str = "unknown";

struct Agent {
    hub: String,
    token: String,
    deployment: Deployment,
}

enum Deployment {
    Compose(Compose),
    Hook(PathBuf),
}

struct Compose {
    file: PathBuf,
    project: String,
    service: String,
    good_image: String,
}

fn required(name: &str) -> io::Result<String> {
    env::var(name)
        .ok()
        .filter(|value| !value.is_empty())
        .ok_or_else(|| io::Error::other(format!("set {name}")))
}

fn slug(value: &str) -> bool {
    !value.is_empty()
        && value.as_bytes()[0].is_ascii_alphanumeric()
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"_-".contains(&byte))
}

fn agent_token(value: &str) -> bool {
    (32..=128).contains(&value.len())
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"_-".contains(&byte))
}

fn release_id(value: &str) -> bool {
    value.strip_prefix("sha256:").is_some_and(|digest| {
        digest.len() == 64
            && digest
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    })
}

impl Agent {
    fn from_env() -> io::Result<Self> {
        let hub = required("SR_HUB")?.trim_end_matches('/').to_owned();
        let token = required("SR_AGENT_TOKEN")?;
        let local = hub
            .strip_prefix("http://127.0.0.1:")
            .is_some_and(|port| port.parse::<u16>().is_ok());
        if !(hub.starts_with("https://") || local)
            || hub
                .bytes()
                .any(|byte| byte.is_ascii_control() || b" ?#@\\\"".contains(&byte))
            || !agent_token(&token)
        {
            return Err(io::Error::other("invalid hub URL or agent token"));
        }
        let deployment = Deployment::from_env()?;
        Ok(Self {
            hub,
            token,
            deployment,
        })
    }

    fn post(&self, route: &str, fields: &str) -> io::Result<String> {
        let mut request = Command::new("curl")
            .env_remove("SR_AGENT_TOKEN")
            .args([
                "-q",
                "--silent",
                "--show-error",
                "--fail",
                "--max-time",
                "5",
                "--max-filesize",
                "4096",
                "--noproxy",
                "*",
                "--config",
                "-",
                "--data",
            ])
            .arg(fields)
            .arg(format!("{}/agent/{}", self.hub, route))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()?;
        request
            .stdin
            .take()
            .expect("piped stdin")
            .write_all(format!("header = \"Authorization: Bearer {}\"\n", self.token).as_bytes())?;
        successful(request.wait_with_output())
    }

    fn rollback(&self, expected: &str, target: &str) -> &'static str {
        if self.deployment.running().as_deref() != Some(expected)
            || self.deployment.target().as_deref() != Some(target)
        {
            return "skipped";
        }
        match self.deployment.apply(expected, target) {
            Ok(true) if self.deployment.running().as_deref() == Some(target) => "applied",
            Ok(false) => "skipped",
            _ => "unknown",
        }
    }

    fn run(&self) -> ! {
        let mut pending_report: Option<String> = None;
        loop {
            let result = if let Some(report) = &pending_report {
                self.post("result", report).map(|_| pending_report = None)
            } else {
                self.poll(&mut pending_report)
            };
            if let Err(error) = result {
                eprintln!("Navi Restore could not complete its request: {error}");
            }
            thread::sleep(Duration::from_secs(2));
        }
    }

    fn poll(&self, pending_report: &mut Option<String>) -> io::Result<()> {
        let running = self.deployment.running();
        let target = self.deployment.target();
        let response = self.post(
            "poll",
            &format!(
                "running={}&target={}",
                running.as_deref().unwrap_or(UNKNOWN),
                target.as_deref().unwrap_or(UNKNOWN),
            ),
        )?;
        if response.is_empty() {
            return Ok(());
        }
        let parts: Vec<_> = response.split_ascii_whitespace().collect();
        let [id, expected, target] = parts.as_slice() else {
            return Err(io::Error::other("invalid command response"));
        };
        let id = id.parse::<u64>().map_err(io::Error::other)?;
        if !release_id(expected) || !release_id(target) || expected == target {
            return Err(io::Error::other("invalid rollback release IDs"));
        }
        let outcome = self.rollback(expected, target);
        *pending_report = Some(format!("id={id}&outcome={outcome}"));
        Ok(())
    }
}

fn successful(result: io::Result<Output>) -> io::Result<String> {
    let output = result?;
    if !output.status.success() {
        return Err(io::Error::other(format!(
            "command exited with {}",
            output.status
        )));
    }
    Ok(String::from_utf8(output.stdout)
        .map_err(io::Error::other)?
        .trim()
        .to_owned())
}

fn timed(program: impl AsRef<OsStr>, seconds: &str) -> Command {
    let mut command = Command::new("timeout");
    command
        .env_remove("SR_AGENT_TOKEN")
        .args(["--kill-after=1s", seconds])
        .arg(program);
    command
}

fn inspected(command: &mut Command) -> Option<String> {
    let value = successful(command.output()).ok()?;
    release_id(&value).then_some(value)
}

impl Deployment {
    fn from_env() -> io::Result<Self> {
        match env::var("SR_ADAPTER").as_deref() {
            Err(env::VarError::NotPresent) | Ok("compose") => {
                Ok(Self::Compose(Compose::from_env()?))
            }
            Ok("hook") => {
                let path = PathBuf::from(required("SR_HOOK")?);
                if !path.is_absolute() {
                    return Err(io::Error::other(
                        "SR_HOOK must be an absolute executable path",
                    ));
                }
                let path = path.canonicalize()?;
                let metadata = path.metadata()?;
                if !metadata.is_file() || metadata.permissions().mode() & 0o111 == 0 {
                    return Err(io::Error::other("SR_HOOK must be an executable file"));
                }
                Ok(Self::Hook(path))
            }
            _ => Err(io::Error::other("SR_ADAPTER must be compose or hook")),
        }
    }

    fn running(&self) -> Option<String> {
        match self {
            Self::Compose(compose) => compose.running(),
            Self::Hook(path) => inspected(timed(path, "4s").arg("observe")),
        }
    }

    fn target(&self) -> Option<String> {
        match self {
            Self::Compose(compose) => inspected(timed("docker", "4s").args([
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                &compose.good_image,
            ])),
            Self::Hook(path) => inspected(timed(path, "4s").arg("target")),
        }
    }

    fn apply(&self, expected: &str, target: &str) -> io::Result<bool> {
        match self {
            Self::Compose(compose) => compose.apply(expected, target),
            Self::Hook(path) => {
                let output = timed(path, "25s")
                    .args(["rollback", expected, target])
                    .output()?;
                match output.status.code() {
                    Some(0) => Ok(true),
                    Some(3) => Ok(false),
                    _ => Err(io::Error::other("rollback hook did not confirm success")),
                }
            }
        }
    }
}

impl Compose {
    fn from_env() -> io::Result<Self> {
        let file = PathBuf::from(required("SR_COMPOSE_FILE")?).canonicalize()?;
        let project = required("SR_PROJECT")?;
        let service = required("SR_SERVICE")?;
        let good_image = required("SR_GOOD_IMAGE")?;
        if !slug(&project)
            || !slug(&service)
            || !good_image.as_bytes()[0].is_ascii_alphanumeric()
            || !good_image
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || b":@/._-".contains(&byte))
        {
            return Err(io::Error::other("invalid Compose configuration"));
        }
        Ok(Self {
            file,
            project,
            service,
            good_image,
        })
    }

    fn command(&self, duration: &str) -> Command {
        let mut command = timed("docker", duration);
        command
            .args(["compose", "--project-name", &self.project, "--file"])
            .arg(&self.file)
            .env("SR_IMAGE", &self.good_image)
            .current_dir(self.file.parent().expect("absolute Compose file"));
        command
    }

    fn running(&self) -> Option<String> {
        let container = successful(
            self.command("4s")
                .args(["ps", "--all", "-q", &self.service])
                .output(),
        )
        .ok()?;
        if !slug(&container) {
            return None;
        }
        inspected(timed("docker", "4s").args(["inspect", "--format", "{{.Image}}", &container]))
    }

    fn apply(&self, expected: &str, target: &str) -> io::Result<bool> {
        let image = inspected(self.command("4s").env("SR_IMAGE", target).args([
            "config",
            "--images",
            &self.service,
        ]));
        if image.as_deref() != Some(target) || self.running().as_deref() != Some(expected) {
            return Ok(false);
        }
        // Pin the image ID so a mutable local tag cannot change the destination.
        successful(
            self.command("25s")
                .env("SR_IMAGE", target)
                .args([
                    "up",
                    "-d",
                    "--no-deps",
                    "--no-build",
                    "--pull",
                    "never",
                    &self.service,
                ])
                .output(),
        )?;
        Ok(true)
    }
}

fn main() -> io::Result<()> {
    let agent = Agent::from_env()?;
    let lock_file = required("SR_LOCK_FILE")?;
    let lock = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .open(lock_file)?;
    lock.try_lock().map_err(io::Error::other)?;
    agent.run()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn image_ids_must_be_full_lowercase_digests() {
        assert!(release_id(&format!("sha256:{}", "ab".repeat(32))));
        assert!(!release_id("checkout:stable"));
        assert!(!release_id("sha256:deadbeef"));
        assert!(!release_id(&format!("sha256:{}", "AC".repeat(32))));
    }

    #[test]
    fn docker_service_and_container_arguments_cannot_be_flags() {
        assert!(slug("checkout-worker_1"));
        assert!(!slug("--all"));
        assert!(!slug("container1\ncontainer2"));
    }

    #[test]
    fn agent_tokens_accept_url_safe_prefixes() {
        assert!(agent_token(&format!("-{}", "x".repeat(31))));
        assert!(agent_token(&"_".repeat(32)));
        assert!(!agent_token(&"x".repeat(129)));
        assert!(!agent_token(&format!("{}\n", "x".repeat(32))));
    }
}
