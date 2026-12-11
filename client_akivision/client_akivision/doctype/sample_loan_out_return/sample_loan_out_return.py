from frappe.model.document import Document
from frappe.utils import today

from client_akivision.utils import sample_custody


class SampleLoanOutReturn(Document):
    def validate(self):
        self.return_date = self.return_date or today()
        self.flags.sample_moves = sample_custody.prepare_return(self)

    def on_submit(self):
        sample_custody.submit_return(self)

    def on_cancel(self):
        sample_custody.cancel_return(self)
