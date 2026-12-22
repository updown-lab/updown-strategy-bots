"""Where the bots keep their files. Default: <repo>/data. Change it with the environment variable PMBOTS_DATA."""
import os

CODE_DIR = os.path.dirname(os.path.abspath(__file__)).replace('\\', '/')
DATA_DIR = os.environ.get('PMBOTS_DATA', os.path.dirname(CODE_DIR) + '/data').replace('\\', '/')
os.makedirs(DATA_DIR + '/locks', exist_ok=True)
