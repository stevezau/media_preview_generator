"""Job lifecycle: when a job may start, how its files reach a worker, and how it waits for one.

Import from the submodules: this package exports nothing itself, so a small module here loads without the engine.

Creating a job:

* :mod:`.sources` names what can create one: a user, a schedule, a webhook.
* :mod:`.join_delay` says how long a webhook's job waits for more files to join it.

Running a job:

* :mod:`.orchestrator` lists a job's files, from a library scan or a webhook, and hands them to the dispatcher.
* :mod:`.dispatcher` keeps the dispatch loop that shares one worker pool between every running job, by priority.
* :mod:`.worker` holds the worker pool and its workers, each processing one file at a time.
* :mod:`.routing` decides which files should run on a GPU worker.
* :mod:`.gpu_fallback` counts the files in a row each GPU had to leave to the CPU.
* :mod:`.file_results` hands every file's outcome to the job it belongs to, for its Files panel.
* :mod:`.worker_naming` builds the worker labels the Dashboard shows.

Waiting for a worker:

* :mod:`.admission` orders the jobs waiting to start.
* :mod:`.group_runtime` applies the saved worker groups, and their hours, to the worker pool.
* :mod:`.node_members` reads which worker nodes can run a group's work now.
* :mod:`.parking` sets a running job aside while no worker is available for it.
* :mod:`.checkpoints` saves what a parked job still has to do, and reads it back.
"""
