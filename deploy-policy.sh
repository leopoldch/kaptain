#!/usr/bin/env bash
# Deploy a Python policy on the existing K3s master.
set -euo pipefail

strategy=${1:-}
case "$strategy" in
  dummy-random|earliest-finish|largest-cpu-capacity|least-allocated|least-used|shortest-estimate|slowed-estimate-fixed|slowed-estimate-learned|tarema|tarema-wait) ;;
  *) [[ $strategy =~ ^kaptain(-b[0-9]+(\.[0-9]+)?)?(-pod(-alone)?|(-l[0-9]+(\.[0-9]+)?(-llm|-placebo)?)?)(-ef)?(-hide)?$ ]] ||
       { echo 'Usage: bash deploy-policy.sh POLICY' >&2; exit 2; } ;;
esac
llm_key=OPENAI_API_KEY  # of the -llm strategies; of the llm prior, ANT_API_KEY when its model is Anthropic's
if [[ -n ${KAPTAIN_LLM_PRIOR:-} && ${PRIOR_MODEL:-} == claude-* ]]; then
  llm_key=ANT_API_KEY
fi
if [[ $strategy != *-llm && $strategy != *-llm-ef && -z ${KAPTAIN_LLM_PRIOR:-} ]]; then
  unset OPENAI_API_KEY ANT_API_KEY  # only the -llm strategies get a key, and any policy of a campaign with the llm prior
elif [[ -z ${!llm_key:-} ]]; then
  echo "$strategy needs $llm_key (the repository secret, in GitHub Actions)." >&2
  exit 2
fi
[[ $llm_key == ANT_API_KEY ]] || unset ANT_API_KEY

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
commit=$(git rev-parse HEAD)
if [[ -n $(git status --porcelain -- bridge/) ]]; then
  echo 'Commit the policy code before deploying.' >&2
  exit 1
fi
kubectl=${KEXP_KUBECTL:-docker exec -i kaptain-k3s kubectl --server=https://10.50.0.1:6443}
ctr=${KAPTAIN_CTR:-docker exec -i kaptain-k3s ctr}
master=${KAPTAIN_MASTER:-alex-master}
run_id="deploy-${GITHUB_RUN_ID:-$(date -u +%s)}-${GITHUB_RUN_ATTEMPT:-1}"
# One tag per deployment, not per workflow run: a campaign deploys many times in one run, and
# a decider whose spec did not change is not restarted, so Kaptain would keep what it learned.
image="kaptain-decider:$commit-$run_id-$(date -u +%Y%m%dt%H%M%Sz)"
changing=0
recovery='Not needed'

k() {
  $kubectl --request-timeout=20s -n kube-system "$@" </dev/null
}
# The same, reading stdin: kubectl runs in the K3s container, which sees no file of this checkout.
ki() {
  $kubectl --request-timeout=20s -n kube-system "$@"
}
ready() {
  k rollout status "deployment/$1" --timeout=180s
}
stop_scheduler() {
  k scale deployment/kaptain-scheduler --replicas=0 || return 1
  k wait --for=delete pod -l app=kaptain-scheduler --timeout=180s
}
rollback() {
  echo 'Restoring the previous policy.'
  stop_scheduler || return 1
  k rollout undo deployment/kaptain-decider --to-revision="$decider_revision" || return 1
  ready kaptain-decider || return 1
  k rollout undo deployment/kaptain-scheduler --to-revision="$scheduler_revision" || return 1
  k scale deployment/kaptain-scheduler --replicas=1 || return 1
  ready kaptain-scheduler || return 1
}
cleanup_images() {
  local images old reference
  images=$(docker image ls kaptain-decider --format '{{.Repository}}:{{.Tag}}') || return 1
  for old in $images; do
    [[ $old == "$image" || $old == "$previous_image" || $old == *':<none>' ]] && continue
    docker image rm "$old" || return 1
  done
  # Untagged leftovers of earlier decider builds (failed or superseded): ours by label only.
  docker image prune -f --filter label=kaptain.io/component=decider >/dev/null || return 1
  images=$($ctr images list -q </dev/null) || return 1
  for reference in $images; do
    old=${reference#docker.io/library/}
    [[ $old == kaptain-decider:* ]] || continue
    [[ $old == "$image" || $old == "$previous_image" ]] && continue
    $ctr images rm "$reference" </dev/null || return 1
  done
}
finish() {
  result=$?
  trap - EXIT INT TERM
  set +e
  status=Success
  if (( result != 0 )); then
    status=Failed
    if (( changing )); then
      if rollback; then
        recovery='Previous policy restored'
      else
        recovery="Failed: restore decider revision $decider_revision and scheduler revision $scheduler_revision"
      fi
    fi
  fi
  {
    echo "### Deployment: $status"
    echo
    echo "- Policy: $strategy (KAPTAIN_SEED=${KAPTAIN_SEED:-7})"
    echo "- Commit: $commit"
    echo "- Image: $image"
    echo "- Rollback: $recovery"
  } | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
  exit "$result"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Check the cluster before building or changing anything.
k get --raw=/readyz
active=$(k get pods --all-namespaces \
  --field-selector=status.phase!=Succeeded,status.phase!=Failed \
  -o 'jsonpath={range .items[?(@.spec.schedulerName=="kaptain-scheduler")]}{.metadata.namespace}/{.metadata.name}{"\n"}{end}')
if [[ -n "$active" ]]; then
  echo "Stop active Kaptain workloads before deploying: $active" >&2
  exit 1
fi
for name in kaptain-decider kaptain-scheduler; do
  ready "$name"
  [[ $(k get deployment "$name" -o 'jsonpath={.spec.replicas}') == 1 ]]
done
revision='{.metadata.annotations.deployment\.kubernetes\.io/revision}'
decider_revision=$(k get deployment kaptain-decider -o "jsonpath=$revision")
scheduler_revision=$(k get deployment kaptain-scheduler -o "jsonpath=$revision")
previous_image=$(k get deployment kaptain-decider \
  -o 'jsonpath={.spec.template.spec.containers[?(@.name=="decider")].image}')
previous_image=${previous_image#docker.io/library/}
[[ $decider_revision =~ ^[1-9][0-9]*$ && $scheduler_revision =~ ^[1-9][0-9]*$ ]]
echo "Previous revisions: decider=$decider_revision scheduler=$scheduler_revision"

# Build and check the image, then import it into K3s.
docker build --label "org.opencontainers.image.revision=$commit" --label kaptain.io/component=decider \
  -t "$image" bridge/
docker run --rm --network none -e "STRATEGY=$strategy" -e OPENAI_API_KEY "$image" \
  uv run --no-sync python -c 'import app; print(app.healthz())'
docker save "$image" | $ctr images import -

# Pause scheduling while the two components switch policies.
changing=1
stop_scheduler
# Kaptain counts the experiment pods: the decider may list pods, nothing else.
ki apply -f - < k8s/decider-rbac.yaml
k patch deployment kaptain-decider --type merge \
  -p '{"spec":{"template":{"spec":{"serviceAccountName":"kaptain-decider","automountServiceAccountToken":true}}}}'
# The decider keeps no key of a previous deployment, then gets those of this one.
k set env deployment/kaptain-decider OPENAI_API_KEY- ANT_API_KEY-
for name in OPENAI_API_KEY ANT_API_KEY; do
  [[ -n ${!name:-} ]] || continue
  secret=kaptain-$(tr 'A-Z_' 'a-z-' <<< "${name%_API_KEY}")
  # Through stdin, never on a command line.
  printf %s "${!name}" |
    ki create secret generic "$secret" --from-file="$name=/dev/stdin" --dry-run=client -o yaml |
    ki apply -f -
  k set env deployment/kaptain-decider --from="secret/$secret"
done
k set image deployment/kaptain-decider decider="$image"
# KAPTAIN_SEED: one independent training of a learning policy per value; the others ignore it.
k set env deployment/kaptain-decider STRATEGY="$strategy" KAPTAIN_SEED="${KAPTAIN_SEED:-7}" \
  PRIOR_MODEL="${PRIOR_MODEL:-}"
ready kaptain-decider
k set env deployment/kaptain-scheduler \
  KAPTAIN_STRATEGY="$strategy" POLICY_VERSION="$commit" RUN_ID="$run_id"
k scale deployment/kaptain-scheduler --replicas=1
ready kaptain-scheduler

# Scheduler readiness also checks that the decider reports the same policy.
selector='app in (kaptain-decider,kaptain-scheduler)'
off_master=$(k get pods -l "$selector" --field-selector="spec.nodeName!=$master" -o name)
[[ -z "$off_master" ]] || { echo "Kaptain pods are outside the master: $off_master" >&2; exit 1; }
k get pods -l "$selector" -o wide

# Keep the deployed image and its predecessor for rollback. Never prune on failure.
cleanup_images || echo 'Warning: image cleanup incomplete; deployment succeeded.' >&2
