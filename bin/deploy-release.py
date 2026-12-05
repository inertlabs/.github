#!/usr/bin/env python3

"""
Deploy a release of a Helium component (platform, connector) to an environment.

This script handles the full deployment workflow, and is safe to re-run:
1. Stop if the version is already live
2. Commit the version to the deploy repo's main and push it
3. Find and apply the Terraform plan, starting one if Terraform Cloud missed the push
4. Wait for deployment to complete
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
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
        tuple: (success: bool, changes_pushed: bool)
            - (True, True) if changes were pushed successfully
            - (True, False) if no changes needed (already up to date)
            - (False, False) if an error occurred
    """
    print(f"\nCommitting and pushing changes ...")

    variables_file = f"terraform/environments/{environment}/variables.tf"
    commit_message = f"[{component}] Deploy {version} to {environment}"

    for attempt in range(1, attempts + 1):
        _reset_to_origin_main(deploy_repo_path)
        if not update_terraform_variables(deploy_repo_path, environment, version, version_variable):
            return (False, False)

        if _git(deploy_repo_path, "diff", "--quiet").returncode == 0:
            print("✓ No changes to commit - version already on main")
            return (True, False)

        result = _git(deploy_repo_path, "commit", "-m", commit_message, "--", variables_file)
        if result.returncode != 0:
            raise DeployRepoError(f"git commit failed: {result.stderr.strip()}")

        print("Pushing to origin ...")
        if _push_main(deploy_repo_path):
            print(f"✓ Committed and pushed: {commit_message}")
            return (True, True)
        if attempt < attempts:
            print(f"  Push rejected, main moved on; retrying from origin/main ({attempt}/{attempts}) ...")

    raise DeployRepoError(f"push still rejected after {attempts} attempts")


def push_empty_release_commit(deploy_repo_path, environment, version, component, attempts=3):
    """
    Push an empty commit for the release to the deploy repo's main. Terraform Cloud fetches every push, so this makes
    main its latest configuration even though no watched file changed (and so no run is queued).
    """
    commit_message = f"[{component}] Deploy {version} to {environment}"
    for attempt in range(1, attempts + 1):
        _reset_to_origin_main(deploy_repo_path)
        result = _git(deploy_repo_path, "commit", "--allow-empty", "-m", commit_message)
        if result.returncode != 0:
            raise DeployRepoError(f"git commit failed: {result.stderr.strip()}")
        if _push_main(deploy_repo_path):
            print(f"✓ Pushed empty commit: {commit_message}")
            return
        if attempt < attempts:
            print(f"  Push rejected, main moved on; retrying from origin/main ({attempt}/{attempts}) ...")
    raise DeployRepoError(f"push of an empty commit still rejected after {attempts} attempts")


def _version_in(variables_text, version_variable):
    match = re.search(rf'variable "{re.escape(version_variable)}"\s*{{[^}}]*?default\s*=\s*"([^"]*)"', variables_text)
    return match.group(1) if match else None


TERRAFORM_API = "https://app.terraform.io/api/v2"

TERRAFORM_DONE_STATUSES = {"apply_queued", "applying", "applied", "confirmed", "planned_and_finished"}
TERRAFORM_FAILED_STATUSES = {"errored", "discarded", "canceled", "force_canceled"}


class TerraformCloudUnavailableError(Exception):
    """Terraform Cloud kept failing transiently (5xx, 429, or a connection error) through every retry."""


class DeployRepoError(Exception):
    """A git operation on the deploy repo failed."""


def _tfc_request(method, url, headers, attempts=6, delay_seconds=10, **kwargs):
    """
    Make a Terraform Cloud API request, retrying transient failures.

    :raises TerraformCloudUnavailableError: when every attempt failed transiently.
    """
    for attempt in range(1, attempts + 1):
        try:
            response = requests.request(method, url, headers=headers, timeout=30, **kwargs)
            if response.status_code != 429 and response.status_code < 500:
                return response
            reason = f"HTTP {response.status_code}"
        except requests.RequestException as e:
            reason = type(e).__name__
        if attempt < attempts:
            print(f"  Terraform Cloud {reason}, retrying in {delay_seconds}s ({attempt}/{attempts}) ...")
            time.sleep(delay_seconds)
    raise TerraformCloudUnavailableError(f"{method} {url} failed after {attempts} attempts: {reason}")


def _is_release_run(message, environment, version, component):
    return message.startswith(f"[{component}] Deploy {version} to {environment}")


def _start_release_run(headers, workspace_id, environment, version, component):
    new_run_resp = _tfc_request("POST", f"{TERRAFORM_API}/runs", headers, json={
        "data": {
            "type": "runs",
            "attributes": {"message": f"[{component}] Deploy {version} to {environment}"},
            "relationships": {"workspace": {"data": {"type": "workspaces", "id": workspace_id}}},
        }
    })
    new_run_resp.raise_for_status()
    return datetime.fromisoformat(new_run_resp.json()['data']['attributes']['created-at'].replace('Z', '+00:00'))


def _current_configuration(headers, workspace_id, deploy_repo_path, environment, version_variable):
    """The commit of the configuration a run started through the API would plan, and the version it sets."""
    workspace_resp = _tfc_request("GET", f"{TERRAFORM_API}/workspaces/{workspace_id}", headers)
    workspace_resp.raise_for_status()
    configuration_id = workspace_resp.json()['data']['relationships']['current-configuration-version']['data']['id']
    ingress_resp = _tfc_request("GET", f"{TERRAFORM_API}/configuration-versions/{configuration_id}/ingress-attributes",
                                headers)
    ingress_resp.raise_for_status()
    commit_sha = ingress_resp.json()['data']['attributes']['commit-sha']

    variables_path = f"terraform/environments/{environment}/variables.tf"
    for args in (("fetch", "origin", "main"), ("show", f"{commit_sha}:{variables_path}")):
        result = _git(deploy_repo_path, *args)
        if result.returncode != 0:
            raise DeployRepoError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return commit_sha, _version_in(result.stdout, version_variable)


def _start_missed_release_run(headers, workspace_id, deploy_repo_path, environment, version, version_variable,
                              component, fetch_timeout_minutes=5):
    """
    Start the release's run when Terraform Cloud has none, because it missed the push (as during an outage). A run
    started through the API plans the workspace's current configuration, the last commit Terraform Cloud fetched, so
    when that doesn't set the version, an empty commit is pushed first for it to fetch. Returns when the run was
    created, or None on failure.
    """
    commit_sha, configured_version = _current_configuration(headers, workspace_id, deploy_repo_path, environment,
                                                            version_variable)
    if configured_version != version:
        print(f"  Terraform Cloud's current configuration ({commit_sha[:8]}) doesn't set {version}, pushing an empty "
              f"commit for it to fetch ...")
        push_empty_release_commit(deploy_repo_path, environment, version, component)
        for _ in range((fetch_timeout_minutes * 60) // 10):
            time.sleep(10)
            commit_sha, configured_version = _current_configuration(headers, workspace_id, deploy_repo_path,
                                                                    environment, version_variable)
            if configured_version == version:
                break
        else:
            print(f"✗ Terraform Cloud didn't fetch a configuration setting {version} within {fetch_timeout_minutes} "
                  f"minutes")
            return None
    print(f"  Starting a [{component}] run for version {version} on {commit_sha[:8]} ...")
    return _start_release_run(headers, workspace_id, environment, version, component)


def find_and_apply_terraform_run(environment, version, terraform_token, component, other_release_prefix,
                                 pushed_at, deploy_repo_path, version_variable, expect_new_run=True,
                                 timeout_minutes=10):
    """
    Find the Terraform run for this release and apply it, discarding competing runs. A new run is one created after
    ``pushed_at``, so an older run of the same version (a rollback or redeploy) isn't mistaken for it. A re-run that had
    nothing to commit (``expect_new_run`` False) applies the release's run if it's still waiting, starts a new one if
    it failed or Terraform Cloud missed the push (see ``_start_missed_release_run``), and otherwise has nothing to do.
    """
    print(f"\nFinding and applying Terraform run ...")

    headers = {
        "Authorization": f"Bearer {terraform_token}",
        "Content-Type": "application/vnd.api+json"
    }

    # Get workspace details
    workspace_resp = _tfc_request("GET", f"{TERRAFORM_API}/organizations/HeliumEdu/workspaces/{environment}",
                                  headers)
    workspace_resp.raise_for_status()
    workspace_id = workspace_resp.json()['data']['id']

    print(f"Workspace ID: {workspace_id}")

    # Wait for and find the [component] run, discard competing runs
    print(f"Waiting for [{component}] Terraform plan for version {version} ...")

    iterations = (timeout_minutes * 60) // 10
    run_id = None

    for i in range(iterations):
        time.sleep(10)

        # Get runs
        try:
            runs_resp = _tfc_request("GET", f"{TERRAFORM_API}/workspaces/{workspace_id}/runs", headers, attempts=1)
        except TerraformCloudUnavailableError as e:
            print(f"  {e}; checking again ...")
            continue
        runs_resp.raise_for_status()
        runs = runs_resp.json().get('data', [])

        # Discard competing runs
        for run in runs:
            run_id_iter = run['id']
            status = run['attributes']['status']
            message = run['attributes'].get('message', '')

            # Discard non-[component] planned/pending runs or wrong version; the other release applies its own
            if status in ['planned', 'pending'] and not message.startswith(other_release_prefix) and \
               not _is_release_run(message, environment, version, component):

                actions = run['attributes'].get('actions', {})
                reject_endpoint = 'cancel' if actions.get('is-cancelable') else 'discard'

                print(f"  Discarding run {run_id_iter}: {message}")
                try:
                    _tfc_request("POST", f"{TERRAFORM_API}/runs/{run_id_iter}/actions/{reject_endpoint}", headers,
                                 json={"comment": f"Discarding in favor of official [{component}] release"})
                except TerraformCloudUnavailableError as e:
                    print(f"  {e}")

        # Find our [component] run (runs are listed newest first)
        release_run = next((run for run in runs
                            if _is_release_run(run['attributes'].get('message', ''), environment, version, component)
                            and (not expect_new_run or
                                 datetime.fromisoformat(run['attributes']['created-at'].replace('Z', '+00:00'))
                                 >= pushed_at)),
                           None)

        if release_run is None:
            if not expect_new_run:
                print(f"  No [{component}] run for version {version}: Terraform Cloud missed the push")
                pushed_at = _start_missed_release_run(headers, workspace_id, deploy_repo_path, environment, version,
                                                      version_variable, component)
                if pushed_at is None:
                    return False
                expect_new_run = True
            continue

        status = release_run['attributes']['status']
        if release_run['attributes'].get('actions', {}).get('is-confirmable'):
            run_id = release_run['id']
            print(f"✓ Found [{component}] run {run_id} for version {version}")
            break
        if status in TERRAFORM_DONE_STATUSES:
            print(f"✓ [{component}] run {release_run['id']} for version {version} is already {status}, "
                  f"nothing to apply")
            return True
        if status in TERRAFORM_FAILED_STATUSES:
            if expect_new_run:
                print(f"✗ [{component}] run {release_run['id']} for version {version} is {status}")
                return False
            print(f"  [{component}] run {release_run['id']} for version {version} is {status}, starting a new run ...")
            pushed_at = _start_release_run(headers, workspace_id, environment, version, component)
            expect_new_run = True

    if not run_id:
        print(f"✗ No [{component}] planned run found within {timeout_minutes} minutes")
        return False

    # Apply the plan
    print(f"Applying Terraform plan {run_id} ...")
    apply_resp = _tfc_request("POST", f"{TERRAFORM_API}/runs/{run_id}/actions/apply", headers,
                              json={"comment": f"[{component}] Apply {version}"})

    if apply_resp.status_code not in [200, 202]:
        print(f"✗ Apply failed with HTTP {apply_resp.status_code}")
        print(f"Response: {apply_resp.text}")
        return False

    print("✓ Apply triggered successfully")
    return True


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
    parser.add_argument("--component", required=True, help="Component to deploy, the commit prefix (e.g., platform)")
    parser.add_argument("--version-variable", required=True, help="Terraform version variable (e.g., helium_version)")
    parser.add_argument("--status-url", required=True, help="URL that reports the live version as JSON `version`")
    parser.add_argument("--other-release-prefix", required=True,
                        help="Commit prefix of the other release's runs, which it applies itself (e.g., [connector])")
    parser.add_argument("--skip-wait", action="store_true", help="Skip waiting for deployment")

    args = parser.parse_args()

    print(f"Starting deployment of version {args.version} to {args.environment} ...")
    print(f"Deploy repo: {args.deploy_repo}")
    print(f"Skip wait: {args.skip_wait}\n")

    # Get required environment variables
    terraform_token = os.environ.get('TERRAFORM_API_TOKEN')
    if not terraform_token:
        print("✗ TERRAFORM_API_TOKEN environment variable required")
        return 1

    if _live_version(args.status_url) == args.version:
        print(f"✓ Version {args.version} is already live in {args.environment}, nothing to deploy")
        return 0

    # Commit and push
    pushed_at = datetime.now(timezone.utc)
    try:
        success, changes_pushed = commit_and_push_changes(args.deploy_repo, args.environment, args.version,
                                                          args.version_variable, args.component)
    except DeployRepoError as e:
        print(f"✗ {e}")
        return 1
    if not success:
        return 1

    # Find and apply Terraform run (a re-run with nothing to commit still applies a run left waiting)
    try:
        if not find_and_apply_terraform_run(args.environment, args.version, terraform_token, args.component,
                                            args.other_release_prefix, pushed_at, args.deploy_repo,
                                            args.version_variable, expect_new_run=changes_pushed):
            return 1
    except (TerraformCloudUnavailableError, DeployRepoError) as e:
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
