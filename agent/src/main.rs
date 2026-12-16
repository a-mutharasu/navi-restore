use std::env;
use std::fs::OpenOptions;
use std::io::{self, Write};
use std::path::PathBuf;
use std::process::{Command, Output, Stdio};
use std::thread;
use std::time::Duration;

const UNKNOWN: &str = "unknown";

struct Agent {
    hub: String,
    token: String,
    compose: PathBuf,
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

fn image_id(value: &str) -> bool {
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
        let compose = PathBuf::from(required("SR_COMPOSE_FILE")?).canonicalize()?;
        let project = required("SR_PROJECT")?;
        let service = required("SR_SERVICE")?;
        let good_image = required("SR_GOOD_IMAGE")?;
        let local = hub
            .strip_prefix("http://127.0.0.1:")
            .is_some_and(|port| port.parse::<u16>().is_ok());
        if !(hub.starts_with("https://") || local)
            || hub
                .bytes()
                .any(|byte| byte.is_ascii_control() || b" ?#@\\\"".contains(&byte))
            || token.len() < 32
            || !slug(&token)
            || !slug(&project)
            || !slug(&service)
            || !good_image.as_bytes()[0].is_ascii_alphanumeric()
            || !good_image
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || b":@/._-".contains(&byte))
        {
            return Err(io::Error::other("invalid agent configuration"));
        }
        Ok(Self {
            hub,
            token,
            compose,
            project,
            service,
            good_image,
        })
    }

    fn compose(&self) -> Command {
        let mut command = Command::new("timeout");
        command
            .env_remove("SR_AGENT_TOKEN")
            .args([
                "--kill-after=2s",
                "25s",
                "docker",
                "compose",
                "--project-name",
            ])
            .arg(&self.project)
            .arg("--file")
            .arg(&self.compose)
            .env("SR_IMAGE", &self.good_image)
            .current_dir(self.compose.parent().expect("absolute Compose file"));
        command
    }

    fn running_image(&self) -> Option<String> {
        let container = successful(
            self.compose()
                .args(["ps", "--all", "-q", &self.service])
                .output(),
        )
        .ok()?;
        if !slug(&container) {
            return None;
        }
        let image = docker_inspect(&["inspect", "--format", "{{.Image}}", &container]).ok()?;
        image_id(&image).then_some(image)
    }

    fn target_image(&self) -> Option<String> {
        let image =
            docker_inspect(&["image", "inspect", "--format", "{{.Id}}", &self.good_image]).ok()?;
        image_id(&image).then_some(image)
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
        if self.running_image().as_deref() != Some(expected)
            || self.target_image().as_deref() != Some(target)
        {
            return "skipped";
        }
        let image = successful(
            self.compose()
                .env("SR_IMAGE", target)
                .args(["config", "--images", &self.service])
                .output(),
        );
        if image.as_deref().ok() != Some(target)
            || self.running_image().as_deref() != Some(expected)
        {
            return "skipped";
        }
        // Compose accepts a locally cached image ID. Pin the image so a mutable tag
        // changing between inspect and up cannot change the rollback destination.
        let result = self
            .compose()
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
            .output();
        match result {
            Ok(output)
                if output.status.success() && self.running_image().as_deref() == Some(target) =>
            {
                "applied"
            }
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
        let running = self.running_image();
        let target = self.target_image();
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
        if !image_id(expected) || !image_id(target) || expected == target {
            return Err(io::Error::other("invalid rollback images"));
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

fn docker_inspect(args: &[&str]) -> io::Result<String> {
    successful(
        Command::new("timeout")
            .env_remove("SR_AGENT_TOKEN")
            .args(["5s", "docker"])
            .args(args)
            .output(),
    )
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
        assert!(image_id(&format!("sha256:{}", "ab".repeat(32))));
        assert!(!image_id("checkout:stable"));
        assert!(!image_id("sha256:deadbeef"));
        assert!(!image_id(&format!("sha256:{}", "AC".repeat(32))));
    }

    #[test]
    fn docker_service_and_container_arguments_cannot_be_flags() {
        assert!(slug("checkout-worker_1"));
        assert!(!slug("--all"));
        assert!(!slug("container1\ncontainer2"));
    }
}
