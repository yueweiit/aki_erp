__version__ = "0.0.1"

from client_akivision import utils
from client_akivision.utils import job_shares
from client_akivision.utils.safety_stock_reorder import patch_reorder_module

job_shares.install()
patch_reorder_module()
