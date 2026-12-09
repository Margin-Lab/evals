package localexecutor

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"strings"

	"github.com/marginlab/margin-eval/runner/runner-core/store"
)

const (
	sealedSidecarImage   = "alpine:3.20"
	sealedNetworkPrefix  = "margin-sealed-"
	sealedTaskAlias      = "margin-task"
	sealedGateAlias      = "margin-gate"
	sealedProxyPort      = 3128
	sealedAuditLogPath   = "/tmp/egress_audit.jsonl"
	sealedAuditLogName   = "egress_audit.jsonl"
	sealedGitInitCommand = `git init -q && git config user.name marginlab && git config user.email sealed@marginlab.ai && git add -A && git commit --allow-empty -q -m "base"`
)

// sealedDefaultAllowHosts lists the exact hostnames each agent may reach in
// sealed mode; --sealed-allow-host values are added to these.
var sealedDefaultAllowHosts = map[string][]string{
	"claude-code":     {"api.anthropic.com", "claude.ai", "claude.com", "platform.claude.com", "bridge.claudeusercontent.com"},
	"codex":           {"api.openai.com", "auth.openai.com", "chatgpt.com"},
	"antigravity-cli": {"oauth2.googleapis.com", "www.googleapis.com", "cloudcode-pa.googleapis.com", "daily-cloudcode-pa.googleapis.com", "cloudaicompanion.googleapis.com", "aiplatform.googleapis.com"},
}

// sealedAllowHostsCSV returns the gatekeeper --allow-hosts value for an agent,
// failing when the agent has no defaults and no extra hosts were supplied.
func sealedAllowHostsCSV(agentName string, extra []string) (string, error) {
	name := strings.TrimSpace(agentName)
	hosts := append([]string(nil), sealedDefaultAllowHosts[name]...)
	for _, host := range extra {
		if host = strings.TrimSpace(host); host != "" {
			hosts = append(hosts, host)
		}
	}
	if len(hosts) == 0 {
		return "", fmt.Errorf("sealed mode has no default egress allowlist for agent %q; pass --sealed-allow-host", name)
	}
	return strings.Join(hosts, ","), nil
}

// sealedProxyEnv is merged into the POST /v1/run env so the agent reaches the
// internet only through the gatekeeper's egress proxy.
func sealedProxyEnv() map[string]string {
	proxyURL := fmt.Sprintf("http://%s:%d", sealedGateAlias, sealedProxyPort)
	noProxy := "localhost,127.0.0.1," + sealedTaskAlias
	return map[string]string{
		"HTTP_PROXY":         proxyURL,
		"HTTPS_PROXY":        proxyURL,
		"http_proxy":         proxyURL,
		"https_proxy":        proxyURL,
		"NO_PROXY":           noProxy,
		"no_proxy":           noProxy,
		"NODE_USE_ENV_PROXY": "1",
	}
}

func (e *Executor) createSealedNetwork(ctx context.Context, bootLog io.Writer, logs *executionLogs) (string, error) {
	suffix := make([]byte, 6)
	if _, err := rand.Read(suffix); err != nil {
		return "", fmt.Errorf("generate sealed network name: %w", err)
	}
	network := sealedNetworkPrefix + hex.EncodeToString(suffix)
	details := map[string]string{"network": network}
	_ = logs.Step(store.ArtifactRoleAgentBoot, "sealed.network.create", "start", "Creating the internal Docker network for sealed mode.", cloneStringMap(details))
	if _, err := e.runDockerWithWriter(ctx, bootLog, "network", "create", "--internal", network); err != nil {
		failedDetails := cloneStringMap(details)
		failedDetails["error"] = err.Error()
		_ = logs.Step(store.ArtifactRoleAgentBoot, "sealed.network.create", "failed", "Failed to create the internal Docker network for sealed mode.", failedDetails)
		return "", err
	}
	_ = logs.Step(store.ArtifactRoleAgentBoot, "sealed.network.create", "completed", "Internal Docker network for sealed mode is ready.", details)
	return network, nil
}

func (e *Executor) removeSealedNetwork(network string, logs *executionLogs) {
	if _, err := e.runDocker(context.Background(), "network", "rm", network); err != nil {
		_ = logs.Step(store.ArtifactRoleAgentBoot, "sealed.network.remove", "warning", "Failed to remove the sealed-mode internal network during teardown.", map[string]string{
			"network": network,
			"error":   err.Error(),
		})
	}
}

func (e *Executor) connectSealedNetwork(ctx context.Context, network, containerID, alias string, logs *executionLogs) error {
	details := map[string]string{
		"network":      network,
		"container_id": containerID,
		"alias":        alias,
	}
	if _, err := e.runDocker(ctx, "network", "connect", "--alias", alias, network, containerID); err != nil {
		failedDetails := cloneStringMap(details)
		failedDetails["error"] = err.Error()
		_ = logs.Step(store.ArtifactRoleAgentBoot, "sealed.network.connect", "failed", "Failed to attach a container to the sealed-mode internal network.", failedDetails)
		return fmt.Errorf("connect container %s to sealed network %s: %w", containerID, network, err)
	}
	_ = logs.Step(store.ArtifactRoleAgentBoot, "sealed.network.connect", "completed", "Container attached to the sealed-mode internal network.", details)
	return nil
}

// startSealedGatekeeper starts the gatekeeper sidecar and returns its container
// ID and the host URL of its reverse proxy. On failure the sidecar is removed.
func (e *Executor) startSealedGatekeeper(ctx context.Context, network, allowHosts string, bootLog io.Writer, logs *executionLogs) (string, string, error) {
	details := map[string]string{
		"image":       sealedSidecarImage,
		"network":     network,
		"allow_hosts": allowHosts,
	}
	_ = logs.Step(store.ArtifactRoleAgentBoot, "sealed.gatekeeper.start", "start", "Starting the sealed-mode gatekeeper sidecar.", cloneStringMap(details))
	sidecarID, baseURL, err := e.runSealedGatekeeper(ctx, network, allowHosts, bootLog, logs)
	if err != nil {
		failedDetails := cloneStringMap(details)
		failedDetails["error"] = err.Error()
		if sidecarID != "" {
			failedDetails["container_id"] = sidecarID
		}
		_ = logs.Step(store.ArtifactRoleAgentBoot, "sealed.gatekeeper.start", "failed", "Failed to start the sealed-mode gatekeeper sidecar.", failedDetails)
		e.removeContainer(context.Background(), sidecarID)
		return "", "", err
	}
	completedDetails := cloneStringMap(details)
	completedDetails["container_id"] = sidecarID
	completedDetails["base_url"] = baseURL
	_ = logs.Step(store.ArtifactRoleAgentBoot, "sealed.gatekeeper.start", "completed", "Sealed-mode gatekeeper sidecar is running.", completedDetails)
	return sidecarID, baseURL, nil
}

func (e *Executor) runSealedGatekeeper(ctx context.Context, network, allowHosts string, bootLog io.Writer, logs *executionLogs) (string, string, error) {
	cidDir, err := os.MkdirTemp("", "marginlab-container-id-*")
	if err != nil {
		return "", "", fmt.Errorf("create docker cidfile dir: %w", err)
	}
	defer os.RemoveAll(cidDir)
	cidFilePath := filepath.Join(cidDir, "cid")
	if _, err := e.runDockerWithWriter(ctx, bootLog,
		"run", "-d",
		"--cidfile", cidFilePath,
		"-p", fmt.Sprintf("127.0.0.1::%d", e.containerPort),
		"--entrypoint", "/bin/sh",
		sealedSidecarImage,
		"-c", "while true; do sleep 3600; done",
	); err != nil {
		sidecarID, _ := readContainerID(cidFilePath)
		return sidecarID, "", err
	}
	sidecarID, err := readContainerID(cidFilePath)
	if err != nil {
		return "", "", err
	}
	if err := e.connectSealedNetwork(ctx, network, sidecarID, sealedGateAlias, logs); err != nil {
		return sidecarID, "", err
	}
	binary, err := e.resolveAgentServerBinaryForContainer(ctx, sidecarID)
	if err != nil {
		return sidecarID, "", err
	}
	if _, err := e.runDockerWithWriter(ctx, bootLog, "exec", sidecarID, "mkdir", "-p", path.Dir(agentServerBinaryPath)); err != nil {
		return sidecarID, "", err
	}
	if _, err := e.runDockerWithWriter(ctx, bootLog, "cp", binary, sidecarID+":"+agentServerBinaryPath); err != nil {
		return sidecarID, "", err
	}
	if _, err := e.runDockerWithWriter(ctx, bootLog, "exec", sidecarID, "chmod", "+x", agentServerBinaryPath); err != nil {
		return sidecarID, "", err
	}
	if _, err := e.runDockerWithWriter(ctx, bootLog,
		"exec", "-d", sidecarID,
		agentServerBinaryPath, "--gatekeeper",
		"--upstream", fmt.Sprintf("http://%s:%d", sealedTaskAlias, e.containerPort),
		"--listen", fmt.Sprintf(":%d", e.containerPort),
		"--proxy-listen", fmt.Sprintf(":%d", sealedProxyPort),
		"--allow-hosts", allowHosts,
		"--audit-log", sealedAuditLogPath,
	); err != nil {
		return sidecarID, "", err
	}
	baseURL, err := e.resolveBaseURL(ctx, sidecarID)
	if err != nil {
		return sidecarID, "", err
	}
	return sidecarID, baseURL, nil
}

// copySealedAuditLog copies the gatekeeper audit log into the instance output
// directory. It is best-effort and only logs a warning on failure.
func (e *Executor) copySealedAuditLog(sidecarID, instanceDir string, logs *executionLogs) {
	dest := filepath.Join(instanceDir, sealedAuditLogName)
	if _, err := e.runDocker(context.Background(), "cp", sidecarID+":"+sealedAuditLogPath, dest); err != nil {
		_ = logs.Step(store.ArtifactRoleAgentControl, "sealed.audit_log.copy", "warning", "Failed to copy the sealed-mode egress audit log from the gatekeeper sidecar.", map[string]string{
			"container_id": sidecarID,
			"source_path":  sealedAuditLogPath,
			"error":        err.Error(),
		})
	}
}

// sealTaskContainer is the sealed-mode pre-run hook: it cuts the task container
// off the default bridge, then, when <workdir>/.git is a directory, streams it
// to a host tarball, deletes it and replaces it with a one-commit repo. It
// returns the tarball path ("" when there was no .git to back up); the caller
// removes that file.
func (e *Executor) sealTaskContainer(ctx context.Context, containerID, workdir string, logs *executionLogs) (string, error) {
	details := map[string]string{"container_id": containerID}
	if _, err := e.runDocker(ctx, "network", "disconnect", "bridge", containerID); err != nil {
		failedDetails := cloneStringMap(details)
		failedDetails["error"] = err.Error()
		_ = logs.Step(store.ArtifactRoleAgentControl, "sealed.network.disconnect_bridge", "failed", "Failed to disconnect the task container from the default bridge network.", failedDetails)
		return "", fmt.Errorf("disconnect task container %s from bridge network: %w", containerID, err)
	}
	_ = logs.Step(store.ArtifactRoleAgentControl, "sealed.network.disconnect_bridge", "completed", "Task container disconnected from the default bridge network.", cloneStringMap(details))

	gitDir, present, err := e.caseGitDirPresent(ctx, containerID, workdir)
	if err != nil {
		return "", err
	}
	details["git_dir"] = gitDir
	if !present {
		_ = logs.Step(store.ArtifactRoleAgentControl, "sealed.git.strip", "completed", "No .git directory in the agent working directory; nothing to strip.", details)
		return "", nil
	}
	_ = logs.Step(store.ArtifactRoleAgentControl, "sealed.git.strip", "start", "Backing up .git to the host and replacing it with a one-commit repository.", cloneStringMap(details))
	backupPath, err := e.stripCaseGitHistory(ctx, containerID, workdir, gitDir)
	if err != nil {
		failedDetails := cloneStringMap(details)
		failedDetails["error"] = err.Error()
		_ = logs.Step(store.ArtifactRoleAgentControl, "sealed.git.strip", "failed", "Failed to strip .git history before the agent run.", failedDetails)
		return backupPath, err
	}
	_ = logs.Step(store.ArtifactRoleAgentControl, "sealed.git.strip", "completed", ".git history backed up and replaced with a one-commit repository.", details)
	return backupPath, nil
}

func (e *Executor) caseGitDirPresent(ctx context.Context, containerID, workdir string) (string, bool, error) {
	workdir = strings.TrimSpace(workdir)
	if workdir == "" {
		return "", false, nil
	}
	gitDir := path.Join(workdir, ".git")
	out, err := e.runDocker(ctx, "exec", containerID, "sh", "-c", `if [ -d "$1" ]; then echo present; else echo absent; fi`, "sh", gitDir)
	if err != nil {
		return gitDir, false, fmt.Errorf("check for %s: %w", gitDir, err)
	}
	switch strings.TrimSpace(out) {
	case "present":
		return gitDir, true, nil
	case "absent":
		return gitDir, false, nil
	default:
		return gitDir, false, fmt.Errorf("check for %s: unexpected output %q", gitDir, out)
	}
}

func (e *Executor) stripCaseGitHistory(ctx context.Context, containerID, workdir, gitDir string) (string, error) {
	backup, err := os.CreateTemp("", "marginlab-sealed-git-*.tar")
	if err != nil {
		return "", fmt.Errorf("create git backup file: %w", err)
	}
	backupPath := backup.Name()
	var stderr bytes.Buffer
	cmd := exec.CommandContext(ctx, e.dockerBinary, "cp", containerID+":"+gitDir, "-")
	cmd.Stdout = backup
	cmd.Stderr = &stderr
	runErr := cmd.Run()
	closeErr := backup.Close()
	if runErr != nil {
		return backupPath, fmt.Errorf("docker cp %s:%s - failed: %w\noutput:\n%s", containerID, gitDir, runErr, stderr.String())
	}
	if closeErr != nil {
		return backupPath, fmt.Errorf("write git backup file: %w", closeErr)
	}
	if _, err := e.runDocker(ctx, "exec", containerID, "rm", "-rf", gitDir); err != nil {
		return backupPath, fmt.Errorf("remove %s: %w", gitDir, err)
	}
	if _, err := e.runDocker(ctx, "exec", "-w", workdir, containerID, "sh", "-c", sealedGitInitCommand); err != nil {
		return backupPath, fmt.Errorf("initialize one-commit repository in %s: %w", workdir, err)
	}
	return backupPath, nil
}

// restoreCaseGitHistory deletes the synthetic .git and restores the original
// from the host tarball before tests are staged. -a keeps the original
// UID/GID, which docker cp otherwise resets to root.
func (e *Executor) restoreCaseGitHistory(ctx context.Context, containerID, workdir, backupPath string, logs *executionLogs) error {
	workdir = strings.TrimSpace(workdir)
	gitDir := path.Join(workdir, ".git")
	details := map[string]string{
		"container_id": containerID,
		"git_dir":      gitDir,
	}
	_ = logs.Step(store.ArtifactRoleAgentControl, "sealed.git.restore", "start", "Restoring the original .git before tests are staged.", cloneStringMap(details))
	restoreErr := func() error {
		if _, err := e.runDocker(ctx, "exec", containerID, "rm", "-rf", gitDir); err != nil {
			return fmt.Errorf("remove synthetic %s: %w", gitDir, err)
		}
		backup, err := os.Open(backupPath)
		if err != nil {
			return fmt.Errorf("open git backup file: %w", err)
		}
		defer backup.Close()
		var out bytes.Buffer
		cmd := exec.CommandContext(ctx, e.dockerBinary, "cp", "-a", "-", containerID+":"+workdir)
		cmd.Stdin = backup
		cmd.Stdout = &out
		cmd.Stderr = &out
		if err := cmd.Run(); err != nil {
			return fmt.Errorf("docker cp -a - %s:%s failed: %w\noutput:\n%s", containerID, workdir, err, out.String())
		}
		return nil
	}()
	if restoreErr != nil {
		failedDetails := cloneStringMap(details)
		failedDetails["error"] = restoreErr.Error()
		_ = logs.Step(store.ArtifactRoleAgentControl, "sealed.git.restore", "failed", "Failed to restore the original .git before tests.", failedDetails)
		return restoreErr
	}
	_ = logs.Step(store.ArtifactRoleAgentControl, "sealed.git.restore", "completed", "Original .git restored before tests.", details)
	return nil
}
