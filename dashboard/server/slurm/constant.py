import os


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', '..'))
REPOSITORY = os.path.join(ROOT, "milabench")


# This should be outside
CLUSTERS = os.path.join(REPOSITORY, "config", "clusters", "clusters.yml")

# Repo templates
SLURM_PROFILES = os.path.join(REPOSITORY, 'config', 'clusters', 'slurm.yaml')
# slurm/<cluster>/: the slurm scripts and pipelines of the dashboard (see templates.py)
SLURM_CLUSTER_SCRIPTS = os.path.join(ROOT, 'slurm')

JOBRUNNER_WORKDIR = "scratch/jobrunner"
JOBRUNNER_LOCAL_CACHE = os.path.abspath(os.path.join(ROOT, 'data'))
SECRETS_FILE = os.path.join(JOBRUNNER_LOCAL_CACHE, '.secrets')


OR = "?"
AND = ","

AFTER = "after"
AFTER_OK = "afterok"
AFTER_ANY = "afterany"
AFTER_NOT_OK = "afternotok"
SINGLETON = "singleton"
