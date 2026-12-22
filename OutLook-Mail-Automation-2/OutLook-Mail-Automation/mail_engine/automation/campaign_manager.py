from mail_engine.stats.batch_ledger import LedgerError
from mail_engine.sender import SenderManager
from mail_engine.auth import Login
from mail_engine.failed_checker import capture_failure

class OutlookHandler:
    sender_session = None
    def __init__(self, driver, sender_excel_path, sender_session=None):
        self.driver = driver
        if sender_session is not None:
            from mail_engine.stats.sender_session import SessionSenderManager
            self.excel = SessionSenderManager(sender_excel_path, sender_session)
        else:
            self.excel = SenderManager(sender_excel_path)
        self.sender_session = sender_session

    # --------------------------------------------------------------------
    # [NEW] Process specific account from Queue
    # --------------------------------------------------------------------
    def process_account(self, row):
        email, password, status, _ = self.excel.get_sender_by_row(row)
        if not email:
            if self.sender_session is not None:
                self.sender_session.stop('SESSION_FAILED','SENDER_UNAVAILABLE')
            return False
            
        # Parse start round from status
        start_round = 1
        if self.sender_session is None and status and ":" in status:
            try:
                parts = status.split(":")
                if len(parts) > 1 and parts[1].isdigit():
                    start_round = int(parts[1]) + 1 # Start from NEXT round

            except Exception:
                pass

        # 1. Login
        if self._perform_login(email, password, row, start_round):
            # Login successful -> Logic handled in _perform_login for status updates
            return True
        return False


    # --------------------------------------------------------------------
    # Internal Login Logic
    # --------------------------------------------------------------------
    def _perform_login(self, email, password, row, start_round=1):


        login_handler = Login(self.driver)
        
        try:
            success = login_handler.outlook_login(email, password)


            if success:
                if self.sender_session is not None:
                    self.sender_session.login_succeeded()
                # 2. Mark LOGGED_IN
                self.excel.mark_sender_logged_in(row)
                
                # 3. Perform Mail Sending Process

                mail_result, sent_count = self._perform_email_sending(email, row, start_round)


                if mail_result:
                    # 4. Mark USED (Final Success)
                    self.excel.mark_sender_used(row, count=sent_count)

                    return True
                else:
                    
                    # Check current status
                    _, _, current_status, _ = self.excel.get_sender_by_row(row)
                    if current_status and current_status.startswith("L("):
                        return True # Return TRUE so worker doesn't think it failed

                    # Only mark PENDING if no mails sent (and thus likely no USED-R/USED-L status set)
                    if sent_count == 0:
                        self.excel.mark_sender_pending(row)
                    return False

            else:
                # Failed Checker (diagnostic only). Provider block / verification screens are recorded as a
                # sanitized classification only — no URL, screenshot or DOM.
                _restricted = bool(login_handler.account_blocked or getattr(login_handler, 'needs_verification', False))
                _kind = getattr(login_handler, 'verification_kind', None)
                capture_failure(
                    self.driver, stage='login', operation='outlook_login', restricted=_restricted,
                    classification=('ACCOUNT_BLOCKED' if login_handler.account_blocked else
                                    ('NEEDS_VERIFICATION' + (f'/{_kind}' if isinstance(_kind, str) and _kind else ''))
                                    if getattr(login_handler, 'needs_verification', False) else 'LOGIN_FAILED'))
                if self.sender_session is not None:
                    outcome = ('BLOCKED' if login_handler.account_blocked else
                               'NEED_VERIFICATION' if getattr(login_handler,'needs_verification',False) else 'LOGIN_FAILED')
                    self.sender_session.stop(outcome)
                if login_handler.account_blocked:
                    self.excel.mark_sender_blocked(row)
                elif getattr(login_handler, "needs_verification", False):
                    self.excel.mark_sender_need_verification(row)
                else:
                    # Login failed -> queued for one deferred retry after this folder's first pass.
                    self.excel.mark_sender_not_logined(row)
                    print(f"⚠️ Login Failed (Generic) → Queued for deferred retry ({email})")
                return False
                
        except LedgerError:
            raise
        except Exception as e:
            if self.sender_session is not None:
                self.sender_session.interrupted(e)
            print(f"💥 Exception in process logic: {e}")
            capture_failure(self.driver, stage='login', operation='_perform_login', exception=e)
            import traceback
            traceback.print_exc()
            self.excel.mark_sender_pending(row)
            return False

    def _perform_email_sending(self, email, row, start_round=1):
        try:
            from mail_engine.automation.sender_worker import MailSender
            if self.sender_session is not None:
                sender = MailSender(self.driver, self.excel, row, email, sender_session=self.sender_session)
            else:
                sender = MailSender(self.driver, self.excel, row, email)

            
            # Call send_process
            result = sender.send_process(start_round=start_round)
            
            # Handle return variations (bool vs tuple)
            if isinstance(result, tuple):
                 return result
            else:
                 # Assume result is boolean success, count is unknown (0)
                 return result, 0
                 
        except LedgerError:
            raise
        except Exception as e:
            if self.sender_session is not None:
                self.sender_session.interrupted(e)
            print(f"❌ Error in mail sending process: {e}")
            capture_failure(self.driver, stage='send', operation='_perform_email_sending', exception=e)
            import traceback
            traceback.print_exc()
            return False, 0
