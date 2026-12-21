#!/usr/bin/env python3

"""
Deploy a release of a Helium component (platform, connector) to an environment.

This script handles the full deployment workflow, and is safe to re-run:
1. Stop if the version is already live
2. Commit the version to the deploy repo's main and push it
3. Wait for the infra repository's Terraform run to apply it (a release applies without approval), dispatching one when
   the version was already on main or the run was cancelled
4. Wait for deployment to complete
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import requests


def update_terraform_variables(deploy_repo_path, environment, version, version_variable):
    """Update the version variable in Terraform."""
    print(f"Updating Terraform variables for {environment} to version {version} ...")

    variables_file = Path(deploy_repo_path) / "terraform" / "environments" / environment / "variables.tf"

    if not variables_file.exists():
        print(f"✗ Variables file not found: {variables_file}")
        return False

    # Read the file
    with open(variables_file, 'r') as f:
        content = f.read()

    # Update only the version variable's default value using awk-like logic
    lines = content.split('\n')
    new_lines = []
    in_version_block = False

    for line in lines:
        if line.strip().startswith(f'variable "{version_variable}"'):
            in_version_block = True
            new_lines.append(line)
        elif in_version_block and 'default' in line:
            # Replace the default value
            new_line = re.sub(
                r'default\s*=\s*"[^"]*"',
                f'default     = "{version}"',
                line
            )
            new_lines.append(new_line)
            in_version_block = False
        else:
            new_lines.append(line)

    # Write back
    with open(variables_file, 'w') as f:
        f.write('\n'.join(new_lines))

    print(f"✓ Updated {variables_file} with version {version}")

    # Show the updated variable
    print(f"\n{version_variable} variable:")
    subprocess.run(["grep", "-A", "2", f'variable "{version_variable}"', str(variables_file)])

    return True


def _git(deploy_repo_path, *args):
    return subprocess.run(["git", *args], cwd=deploy_repo_path, capture_output=True, text=True)


def _reset_to_origin_main(deploy_repo_path):
    for args in (("fetch", "origin", "main"), ("reset", "--hard", "origin/main")):
        result = _git(deploy_repo_path, *args)
        if result.returncode != 0:
            raise DeployRepoError(f"git {' '.join(args)} failed: {result.stderr.strip()}")


def _push_main(deploy_repo_path):
    result = _git(deploy_repo_path, "push", "origin", "main")
    if result.returncode == 0:
        return True
    if "[rejected]" in result.stderr:
        return False
    raise DeployRepoError(f"git push failed: {result.stderr.strip()}")


def commit_and_push_changes(deploy_repo_path, environment, version, version_variable, component, attempts=3):
    """
    Commit the version to the deploy repo's main and push it. Each attempt starts from origin/main, so a push the other
    release made in between is built on rather than lost.

    Returns:
        tuple: (success: bool, pushed_sha: str or None)
            - (True, sha) if changes were pushed successfully
            - (True, None) if no changes needed (already up to date)
            - (False, None) if an error occurred
    """
    print(f"\nCommitting and pushing changes ...")

    variables_file = f"terraform/environments/{environment}/variables.tf"
    commit_message = f"[{component}] Deploy {version} to {environment}"

    for attempt in range(1, attempts + 1):
        _reset_to_origin_main(deploy_repo_path)
        if not update_terraform_variables(deploy_repo_path, environment, version, version_variable):
            return (False, None)

        if _git(deploy_repo_path, "diff", "--quiet").returncode == 0:
            print("✓ No changes to commit - version already on main")
            return (True, None)

        result = _git(deploy_repo_path, "commit", "-m", commit_message, "--", variables_file)
        if result.returncode != 0:
            raise DeployRepoError(f"git commit failed: {result.stderr.strip()}")

        print("Pushing to origin ...")
        if _push_main(deploy_repo_path):
            print(f"✓ Committed and pushed: {commit_message}")
            return (True, _git(deploy_repo_path, "rev-parse", "HEAD").stdout.strip())
        if attempt < attempts:
            print(f"  Push rejected, main moved on; retrying from origin/main ({attempt}/{attempts}) ...")

    raise DeployRepoError(f"push still rejected after {attempts} attempts")


class GitHubUnavailableError(Exception):
    """GitHub kept failing transiently (5xx, 429, or a connection error) through every retry."""


class DeployRepoError(Exception):
    """A git operation on the deploy repo failed."""


def _github_request(method, path, token, attempts=6, delay_seconds=10, **kwargs):
    """
    Make a GitHub API request, retrying transient failures.

    :raises GitHubUnavailableError: when every attempt failed transiently.
    """
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    for attempt in range(1, attempts + 1):
        try:
            response = requests.request(method, f"https://api.github.com/{path}", headers=headers, timeout=30,
                                        **kwargs)
        except requests.RequestException as e:
            reason = type(e).__name__
        else:
            if response.status_code != 429 and response.status_code < 500:
                response.raise_for_status()
                return response
            reason = f"HTTP {response.status_code}"
        if attempt < attempts:
            print(f"  GitHub {reason}, retrying in {delay_seconds}s ({attempt}/{attempts}) ...")
            time.sleep(delay_seconds)
    raise GitHubUnavailableError(f"{method} {path} failed after {attempts} attempts: {reason}")


def _find_push_run(repository, token, commit_sha, timeout_minutes=5):
    """The Terraform run the release's push started, or None if none started within ``timeout_minutes``."""
    for _ in range((timeout_minutes * 60) // 10):
        time.sleep(10)
        runs = _github_request("GET", f"repos/{repository}/actions/workflows/terraform.yml/runs", token,
                               params={"head_sha": commit_sha, "event": "push"}).json()["workflow_runs"]
        if runs:
            return min(runs, key=lambda run: run["created_at"])["id"]
    return None


def _dispatch_run(repository, token, environment):
    """Start a Terraform run for the environment; the bot's dispatch is a release, applying main without approval."""
    print(f"  Dispatching a Terraform run for {environment} ...")
    response = _github_request("POST", f"repos/{repository}/actions/workflows/terraform.yml/dispatches", token,
                               json={"ref": "main", "inputs": {"environment": environment},
                                     "return_run_details": True})
    return response.json()["workflow_run_id"]


def _wait_for_run(repository, token, run_id, timeout_minutes=120):
    """The run's conclusion once it completes, or None if it doesn't within ``timeout_minutes``."""
    deadline = time.monotonic() + timeout_minutes * 60
    while time.monotonic() < deadline:
        try:
            run = _github_request("GET", f"repos/{repository}/actions/runs/{run_id}", token, attempts=1).json()
            if run["status"] == "completed":
                return run["conclusion"]
        except GitHubUnavailableError as e:
            print(f"  {e}; checking again ...")
        time.sleep(20)
    return None


def wait_for_terraform_run(repository, token, environment, commit_sha):
    """
    Wait for ``repository``'s Terraform run that applies the release: the push run for ``commit_sha``, or a dispatched
    one when the version was already on main (``commit_sha`` None, a re-run of a deploy). A run cancelled while it
    queued is replaced by one dispatched run.
    """
    if commit_sha is None:
        print("\nVersion already on main")
        run_id = _dispatch_run(repository, token, environment)
    else:
        print(f"\nWaiting for the Terraform run for {commit_sha[:8]} ...")
        run_id = _find_push_run(repository, token, commit_sha)
        if run_id is None:
            print("✗ No Terraform run started within 5 minutes")
            return False

    for attempt in (1, 2):
        print(f"✓ Found Terraform run https://github.com/{repository}/actions/runs/{run_id}")
        conclusion = _wait_for_run(repository, token, run_id)
        if conclusion == "success":
            print("✓ Terraform run succeeded")
            return True
        if conclusion is None:
            print("✗ Terraform run didn't finish within 120 minutes")
            return False
        if conclusion != "cancelled" or attempt == 2:
            break
        print("  Terraform run was cancelled")
        run_id = _dispatch_run(repository, token, environment)
    print(f"✗ Terraform run concluded {conclusion}")
    return False


def _live_version(status_url):
    try:
        response = requests.get(status_url, timeout=10)
        if response.status_code == 200:
            return response.json().get('version', 'unknown')
        print(f"  API returned HTTP {response.status_code}")
    except Exception as e:
        print(f"  API error: {e}")
    return None


def wait_for_deployment(environment, version, status_url, timeout_minutes=20):
    """Wait for the release's status URL to report the new version."""
    print(f"\nWaiting for deployment to be live ...")

    info_uri = status_url

    print(f"Checking {info_uri} for version {version} ...")

    iterations = (timeout_minutes * 60) // 20

    for i in range(iterations):
        time.sleep(20)

        current_version = _live_version(info_uri)
        if current_version is not None:
            print(f"  Current version: {current_version} (waiting for {version})")

            if current_version == version:
                print(f"✓ Version {version} is now live in {environment}!")
                return True

    print(f"✗ Deployment did not complete within {timeout_minutes} minutes")
    return False


def main():
    parser = argparse.ArgumentParser(description="Deploy a component release")
    parser.add_argument("version", help="Version to deploy (e.g., 1.18.10)")
    parser.add_argument("environment", choices=["dev", "prod"], help="Environment to deploy to")
    parser.add_argument("--deploy-repo", required=True, help="Path to deploy repository")
    parser.add_argument("--infra-repository", required=True,
                        help="Infra repository, owner/name (e.g., inertlabs/infra)")
    parser.add_argument("--component", required=True, help="Component to deploy, the commit prefix (e.g., platform)")
    parser.add_argument("--version-variable", required=True, help="Terraform version variable (e.g., helium_version)")
    parser.add_argument("--status-url", required=True, help="URL that reports the live version as JSON `version`")
    parser.add_argument("--skip-wait", action="store_true", help="Skip waiting for deployment")

    args = parser.parse_args()

    print(f"Starting deployment of version {args.version} to {args.environment} ...")
    print(f"Deploy repo: {args.deploy_repo}")
    print(f"Skip wait: {args.skip_wait}\n")

    # Get required environment variables
    github_token = os.environ.get('GITHUB_TOKEN')
    if not github_token:
        print("✗ GITHUB_TOKEN environment variable required")
        return 1

    if _live_version(args.status_url) == args.version:
        print(f"✓ Version {args.version} is already live in {args.environment}, nothing to deploy")
        return 0

    # Commit and push
    try:
        success, pushed_sha = commit_and_push_changes(args.deploy_repo, args.environment, args.version,
                                                      args.version_variable, args.component)
    except DeployRepoError as e:
        print(f"✗ {e}")
        return 1
    if not success:
        return 1

    try:
        if not wait_for_terraform_run(args.infra_repository, github_token, args.environment, pushed_sha):
            return 1
    except (GitHubUnavailableError, requests.HTTPError) as e:
        print(f"✗ {e}")
        return 1

    # Wait for deployment
    if not args.skip_wait:
        if not wait_for_deployment(args.environment, args.version, args.status_url):
            return 1

    print(f"\n✓ Deployment complete!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
