# cp-eval GPU guard

A namespace-scoped safety layer for running GPU fleets on a shared cluster.

- Fleet Deployments carry the label `cp-eval/gpu=true` and sit at 0 replicas between runs.
- A run holds a Lease `cp-eval-run` (TTL 300 s, renewed every 60 s, hard deadline in the annotation `cp-eval-hard-deadline`).
- The guard CronJob runs every minute in the cluster. It scales every `cp-eval/gpu=true` Deployment to 0 when the Lease is missing, expired or past its deadline, and marks it with the annotation `cp-eval-reaped=<reason>@<time>`. It never touches unlabelled objects.
- ResourceQuota `cp-eval-gpu` caps GPU requests in the namespace. It applies to every workload in the namespace, not only ours.
- Every object carries `cp-eval/managed=true`; teardown acts only on that label.

GPUs are released within about 8 minutes of the last renewal: TTL plus the guard period plus pod termination.

```sh
NS=<ns> GPU_QUOTA=16 sh install.sh                  # install / update
NS=<ns> sh lease.sh start <run-id> <max-minutes>    # begin a run
NS=<ns> sh lease.sh renew-loop 60 &                 # keep it alive (the run's conductor does this)
NS=<ns> sh lease.sh end                             # end the run; the guard reaps the fleet
```

Test plan: S0 (no GPUs, dummy fleet in `manifests/test-objects.yaml`), then S1 (a 1-GPU pod, then a small P/D fleet).
