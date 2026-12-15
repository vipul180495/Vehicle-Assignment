import gc
import json
import unittest
from unittest.mock import MagicMock, patch
from pathlib import Path

import server


class ResponseRecorder:
    def send_json(self, value, status=200):
        self.value = value
        self.status = status
        return value


class DeleteDuplicateVehicleTests(unittest.TestCase):
    def setUp(self):
        server.USE_POSTGRES = False
        server.DB_PATH = Path(__file__).resolve().parent / ".test_vehicle_delete.db"
        self.remove_test_database()
        server.init_db()
        # Legacy scenarios use member 1 as an active fixture.
        with server.connect() as db:
            server.execute(db, "UPDATE members SET is_active=1,available_today=1 WHERE id=1")

    def tearDown(self):
        self.remove_test_database()

    def remove_test_database(self):
        gc.collect()
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(server.DB_PATH) + suffix)
            if path.exists():
                path.unlink()

    def seed_vehicle(self, vin, status, assigned=True):
        with server.connect() as db:
            cursor = server.execute(
                db,
                "INSERT INTO vehicles(vin,program,location,status,assigned_to,assignment_type,assigned_at) VALUES(?,?,?,?,?,?,?)",
                (vin, "DT ICE", "FREC", status, 1 if assigned else None,
                 "Auto" if assigned else None, "2026-09-11T12:00:00+00:00" if assigned else None),
            )
            vehicle_id = cursor.lastrowid
            if assigned:
                server.execute(
                    db,
                    "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                    (vehicle_id, "Assigned", 1, "Auto", "2026-09-11T12:00:00+00:00"),
                )
            return vehicle_id

    def test_delete_duplicate_corrects_counts_and_load(self):
        duplicate_id = self.seed_vehicle("DUP100", "Assigned")
        self.seed_vehicle("DUP100", "Completed")
        with server.connect() as db:
            server.execute(
                db,
                "UPDATE members SET current_load=1,overall_load=2,auto_count=2 WHERE id=1",
            )

        response = ResponseRecorder()
        server.Handler.delete_duplicate_vehicle(response, duplicate_id)

        self.assertEqual(response.status, 200)
        with server.connect() as db:
            member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            self.assertEqual(member["current_load"], 0)
            self.assertEqual(member["overall_load"], 1)
            self.assertEqual(member["auto_count"], 1)
            self.assertEqual(
                server.execute(db, "SELECT COUNT(*) total FROM vehicles WHERE vin='DUP100'").fetchone()["total"],
                1,
            )
            self.assertEqual(
                server.execute(db, "SELECT COUNT(*) total FROM events WHERE vehicle_id=?", (duplicate_id,)).fetchone()["total"],
                0,
            )

    def test_unique_vin_cannot_be_deleted(self):
        vehicle_id = self.seed_vehicle("ONLY100", "Completed")
        response = ResponseRecorder()

        server.Handler.delete_duplicate_vehicle(response, vehicle_id)

        self.assertEqual(response.status, 409)
        with server.connect() as db:
            self.assertEqual(
                server.execute(db, "SELECT COUNT(*) total FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()["total"],
                1,
            )

    def test_hold_frees_engineer_and_assigns_oldest_queue(self):
        active_id = self.seed_vehicle("ACTIVE100", "Assigned")
        queued_id = self.seed_vehicle("QUEUE100", "Queued", assigned=False)
        with server.connect() as db:
            server.execute(db, "UPDATE members SET available_today=0 WHERE id<>1")
            server.execute(
                db,
                "UPDATE members SET current_load=1,overall_load=1,auto_count=1 WHERE id=1",
            )

        response = ResponseRecorder()
        server.Handler.hold_vehicle(response, active_id, {"reason": "Waiting for electrical team"})

        self.assertEqual(response.status, 200)
        self.assertEqual(response.value["autoAssigned"], "QUEUE100")
        with server.connect() as db:
            held = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (active_id,)).fetchone()
            queued = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (queued_id,)).fetchone()
            member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            self.assertEqual(held["status"], "On Hold")
            self.assertEqual(held["hold_reason"], "Waiting for electrical team")
            self.assertEqual(queued["status"], "Assigned")
            self.assertEqual(member["current_load"], 1)
            self.assertEqual(member["overall_load"], 2)

    def test_ready_vehicle_resumes_before_new_queue_after_completion(self):
        current_id = self.seed_vehicle("CURRENT100", "Assigned")
        ready_id = self.seed_vehicle("READY100", "Ready")
        self.seed_vehicle("QUEUE200", "Queued", assigned=False)
        with server.connect() as db:
            server.execute(db, "UPDATE vehicles SET hold_reason='External work complete' WHERE id=?", (ready_id,))
            server.execute(db, "UPDATE members SET current_load=1,overall_load=2,auto_count=2 WHERE id=1")

        response = ResponseRecorder()
        server.Handler.complete_vehicle(response, current_id)

        self.assertEqual(response.status, 200)
        self.assertEqual(response.value["resumed"], "READY100")
        self.assertIsNone(response.value["autoAssigned"])
        with server.connect() as db:
            ready = server.execute(db, "SELECT status FROM vehicles WHERE id=?", (ready_id,)).fetchone()
            queued = server.execute(db, "SELECT status FROM vehicles WHERE vin='QUEUE200'").fetchone()
            self.assertEqual(ready["status"], "Assigned")
            self.assertEqual(queued["status"], "Queued")

    def test_manager_can_correct_then_cancel_mistaken_assignment(self):
        vehicle_id = self.seed_vehicle("WRONG100", "Assigned")
        with server.connect() as db:
            server.execute(
                db, "UPDATE members SET current_load=1,overall_load=1,auto_count=1 WHERE id=1"
            )
        response = ResponseRecorder()

        server.Handler.edit_vehicle(response, vehicle_id, {
            "vin": "RIGHT100", "program": "HDCC", "location": "CTC", "comments": "Corrected"
        })
        self.assertEqual(response.status, 200)
        server.Handler.cancel_assignment(response, vehicle_id)

        self.assertEqual(response.status, 200)
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            self.assertEqual(vehicle["vin"], "RIGHT100")
            self.assertEqual(vehicle["program"], "HDCC")
            self.assertEqual(vehicle["location"], "CTC")
            self.assertEqual(vehicle["status"], "Queued")
            self.assertIsNone(vehicle["assigned_to"])
            self.assertEqual(member["current_load"], 0)
            self.assertEqual(member["overall_load"], 0)
            self.assertEqual(member["auto_count"], 0)

    def test_edit_can_transfer_mistaken_assignee_and_count(self):
        vehicle_id = self.seed_vehicle("ASSIGNEE100", "Assigned")
        with server.connect() as db:
            server.execute(db, "UPDATE members SET current_load=1,overall_load=1,auto_count=1 WHERE id=1")
        response = ResponseRecorder()

        server.Handler.edit_vehicle(response, vehicle_id, {
            "vin": "ASSIGNEE100", "program": "DT ICE", "location": "FREC",
            "comments": "", "memberId": 2,
        })

        self.assertEqual(response.status, 200)
        self.assertTrue(response.value["assigneeChanged"])
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            old_member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            new_member = server.execute(db, "SELECT * FROM members WHERE id=2").fetchone()
            self.assertEqual(vehicle["assigned_to"], 2)
            self.assertEqual(old_member["current_load"], 0)
            self.assertEqual(old_member["overall_load"], 0)
            self.assertEqual(old_member["auto_count"], 0)
            self.assertEqual(new_member["current_load"], 1)
            self.assertEqual(new_member["overall_load"], 1)
            self.assertEqual(new_member["auto_count"], 1)

    def test_permanent_cancel_is_final_and_reverses_assignment_count(self):
        vehicle_id = self.seed_vehicle("CANCEL100", "Assigned")
        with server.connect() as db:
            server.execute(db, "UPDATE members SET current_load=1,overall_load=1,auto_count=1 WHERE id=1")
        response = ResponseRecorder()

        server.Handler.cancel_vehicle(response, vehicle_id, {"reason": "Vehicle removed from program"})

        self.assertEqual(response.status, 200)
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            self.assertEqual(vehicle["status"], "Cancelled")
            self.assertEqual(vehicle["cancellation_reason"], "Vehicle removed from program")
            self.assertIsNotNone(vehicle["cancelled_at"])
            self.assertEqual(member["current_load"], 0)
            self.assertEqual(member["overall_load"], 0)
            self.assertEqual(member["auto_count"], 0)

    def test_external_work_is_recorded_without_changing_home_location(self):
        response = ResponseRecorder()
        server.Handler.create_external_work(response, {
            "vin": "EXT100", "program": "DT ICE", "location": "Auburn Hills",
            "comments": "Assigned directly on site", "memberId": 1,
            "status": "Assigned", "assignedDate": "2026-09-23", "sendTeams": False,
        })

        self.assertEqual(response.status, 200)
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE vin='EXT100'").fetchone()
            member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            self.assertEqual(vehicle["assignment_type"], "External")
            self.assertEqual(vehicle["status"], "Assigned")
            self.assertEqual(vehicle["location"], "AUBURN HILLS")
            self.assertEqual(member["location"], "FREC")
            self.assertEqual(member["current_load"], 1)
            self.assertEqual(member["overall_load"], 1)
            self.assertEqual(member["auto_count"], 0)
            self.assertEqual(member["manual_count"], 0)

    def test_vehicle_history_tracks_previous_engineer_on_reassignment(self):
        vehicle_id = self.seed_vehicle("HISTORY100", "Assigned")
        with server.connect() as db:
            server.execute(db, "INSERT INTO events(vehicle_id,event_type,member_id,details,created_at) VALUES(?,?,?,?,?)",
                           (vehicle_id, "Reassigned", 2, "Coverage change", "2026-09-11T13:00:00+00:00"))
        response = ResponseRecorder()

        server.Handler.vehicle_history(response, vehicle_id)

        self.assertEqual(response.status, 200)
        reassigned = response.value["history"][-1]
        self.assertEqual(reassigned["event_type"], "Reassigned")
        self.assertEqual(reassigned["member_name"], "Elias Saleh")
        self.assertEqual(reassigned["previous_engineer"], "Dheeraj Adabala")
        self.assertEqual(reassigned["details"], "Coverage change")

    def test_reassignment_transfers_count_from_previous_engineer(self):
        vehicle_id = self.seed_vehicle("REASSIGN100", "Assigned")
        with server.connect() as db:
            server.execute(db, "UPDATE members SET current_load=1,overall_load=4,auto_count=3,manual_count=1 WHERE id=1")
            server.execute(db, "UPDATE members SET current_load=0,overall_load=2,auto_count=2,manual_count=0 WHERE id=2")
        response = ResponseRecorder()

        server.Handler.reassign_vehicle(response, vehicle_id, {
            "memberId": 2, "reason": "Coverage change",
        })

        self.assertEqual(response.status, 200)
        with server.connect() as db:
            previous = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            new = server.execute(db, "SELECT * FROM members WHERE id=2").fetchone()
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            self.assertEqual(previous["current_load"], 0)
            self.assertEqual(previous["overall_load"], 3)
            self.assertEqual(previous["auto_count"], 2)
            self.assertEqual(previous["manual_count"], 1)
            self.assertEqual(new["current_load"], 1)
            self.assertEqual(new["overall_load"], 3)
            self.assertEqual(new["manual_count"], 1)
            self.assertEqual(vehicle["assigned_to"], 2)

    def test_ticket_assignment_is_recorded_without_changing_workload_counts(self):
        vehicle_id = self.seed_vehicle("TICKET100", "Assigned")
        with server.connect() as db:
            server.execute(db, "UPDATE members SET current_load=1,overall_load=3,auto_count=2,manual_count=1 WHERE id=1")
        response = ResponseRecorder()

        server.Handler.assign_ticket(response, vehicle_id)

        self.assertEqual(response.status, 200)
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            event = server.execute(db, "SELECT * FROM events WHERE vehicle_id=? AND event_type='Ticket Assigned'", (vehicle_id,)).fetchone()
            self.assertEqual(vehicle["ticket_assigned"], 1)
            self.assertIsNotNone(vehicle["ticket_assigned_at"])
            self.assertIsNotNone(event)
            self.assertEqual(member["current_load"], 1)
            self.assertEqual(member["overall_load"], 3)
            self.assertEqual(member["auto_count"], 2)
            self.assertEqual(member["manual_count"], 1)

    @patch("server.safe_notify_teams", return_value=True)
    def test_ticket_assignment_sends_notification_to_assigned_engineer(self, mock_notify):
        vehicle_id = self.seed_vehicle("TICKET200", "Assigned")
        response = ResponseRecorder()

        server.Handler.assign_ticket(response, vehicle_id)

        self.assertEqual(response.status, 200)
        mock_notify.assert_called_once()
        vehicle_arg, member_arg, assignment_type = mock_notify.call_args[0]
        self.assertEqual(assignment_type, "Ticket Assigned")
        self.assertEqual(vehicle_arg["vin"], "TICKET200")
        self.assertEqual(member_arg["name"], "Dheeraj Adabala")

    @patch("server.urllib.request.urlopen")
    def test_ticket_assignment_notification_omits_fact_details(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.__enter__.return_value.status = 200
        mock_urlopen.return_value = mock_response

        with patch.dict(server.os.environ, {"TEAMS_WEBHOOK_URL": "https://example.test/webhook"}):
            result = server.notify_teams({"vin": "TICKET300", "program": "WS REEV", "location": "FREC", "status": "Completed"},
                                        {"name": "Vipul Prajapati"}, "Ticket Assigned")

        self.assertTrue(result)
        request = mock_urlopen.call_args[0][0]
        payload = json.loads(request.data.decode())
        body = payload["attachments"][0]["content"]["body"]
        self.assertEqual([item["type"] for item in body], ["TextBlock", "TextBlock"])
        self.assertIn("<at>Vipul Prajapati</at> you got assigned ticket for VIN TICKET300", body[1]["text"])
        self.assertEqual(body[1]["color"], "Accent")
        self.assertIn("mention", json.dumps(body[1].get("msteams", {}), default=str))
        self.assertNotIn("FactSet", [item["type"] for item in body])

    def test_upcoming_vehicle_waits_until_arrival_then_auto_assigns(self):
        created = ResponseRecorder()
        server.Handler.create_upcoming_vehicle(created, {
            "vin": "UPCOMING100", "program": "DT ICE", "location": "FREC", "comments": "Expected tomorrow",
        })
        vehicle_id = created.value["id"]
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            self.assertEqual(vehicle["status"], "Upcoming")
            self.assertIsNone(vehicle["assigned_to"])

        arrived = ResponseRecorder()
        server.Handler.activate_upcoming_vehicle(arrived, vehicle_id)

        self.assertEqual(arrived.status, 200)
        self.assertEqual(arrived.value["assignedTo"], "Dheeraj Adabala")
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            self.assertEqual(vehicle["status"], "Assigned")
            self.assertEqual(vehicle["assigned_to"], 1)
            self.assertEqual(member["current_load"], 1)
            self.assertEqual(member["overall_load"], 1)

    def test_dt_ice_ffb_program_is_accepted(self):
        response = ResponseRecorder()

        server.Handler.create_upcoming_vehicle(response, {
            "vin": "ICEFFB100", "program": "DT ICE FFB", "location": "FREC", "comments": "",
        })

        self.assertEqual(response.status, 201)
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (response.value["id"],)).fetchone()
            self.assertEqual(vehicle["program"], "DT ICE FFB")

    def test_same_day_duplicate_warns_and_can_be_added_anyway(self):
        first = ResponseRecorder()
        payload = {
            "vin": "SAME-DAY100", "program": "DT ICE", "location": "FREC", "comments": "",
        }
        server.Handler.create_upcoming_vehicle(first, payload)
        warning = ResponseRecorder()

        server.Handler.create_upcoming_vehicle(warning, payload)

        self.assertEqual(warning.status, 409)
        self.assertTrue(warning.value["possibleDuplicate"])
        self.assertEqual(len(warning.value["existing"]), 1)

        allowed = ResponseRecorder()
        server.Handler.create_upcoming_vehicle(allowed, {**payload, "allowDuplicate": True})
        self.assertEqual(allowed.status, 201)
        with server.connect() as db:
            total = server.execute(db, "SELECT COUNT(*) total FROM vehicles WHERE vin='SAME-DAY100'").fetchone()["total"]
            self.assertEqual(total, 2)

    def test_upcoming_vehicle_can_be_manually_assigned_on_arrival(self):
        created = ResponseRecorder()
        server.Handler.create_upcoming_vehicle(created, {
            "vin": "UPMANUAL100", "program": "DT ICE", "location": "FREC", "comments": "",
        })
        vehicle_id = created.value["id"]
        arrived = ResponseRecorder()

        server.Handler.activate_upcoming_vehicle(arrived, vehicle_id, {
            "assignMode": "Manual", "memberId": 2,
        })

        self.assertEqual(arrived.status, 200)
        self.assertEqual(arrived.value["assignedTo"], "Elias Saleh")
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            member = server.execute(db, "SELECT * FROM members WHERE id=2").fetchone()
            self.assertEqual(vehicle["status"], "Assigned")
            self.assertEqual(vehicle["assigned_to"], 2)
            self.assertEqual(vehicle["assignment_type"], "Manual")
            self.assertEqual(member["current_load"], 1)
            self.assertEqual(member["overall_load"], 1)
            self.assertEqual(member["manual_count"], 1)

    def test_auto_assignment_uses_available_engineers_across_locations(self):
        vehicle_id = self.seed_vehicle("CTC-AUTO100", "Queued", assigned=False)
        with server.connect() as db:
            server.execute(db, "UPDATE vehicles SET location='CTC' WHERE id=?", (vehicle_id,))
        response = ResponseRecorder()

        server.Handler.assign_vehicle(response, vehicle_id, {"assignMode": "Auto"})

        self.assertEqual(response.status, 200)
        self.assertEqual(response.value["assignedTo"], "Dheeraj Adabala")
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            self.assertEqual(vehicle["location"], "CTC")
            self.assertEqual(vehicle["assigned_to"], 1)
            self.assertEqual(member["location"], "FREC")
            self.assertEqual(member["current_load"], 1)

    def test_ctc_upcoming_vehicle_auto_assigns_from_shared_team_pool(self):
        created = ResponseRecorder()
        server.Handler.create_upcoming_vehicle(created, {
            "vin": "CTC-UPCOMING100", "program": "HDCC", "location": "CTC", "comments": "Pilot",
        })
        arrived = ResponseRecorder()

        server.Handler.activate_upcoming_vehicle(arrived, created.value["id"], {"assignMode": "Auto"})

        self.assertEqual(arrived.status, 200)
        self.assertEqual(arrived.value["assignedTo"], "Dheeraj Adabala")
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (created.value["id"],)).fetchone()
            self.assertEqual(vehicle["status"], "Assigned")
            self.assertEqual(vehicle["location"], "CTC")
            self.assertEqual(vehicle["assigned_to"], 1)

    def test_completion_assigns_oldest_queued_vehicle_across_locations(self):
        active_id = self.seed_vehicle("FREC-ACTIVE100", "Assigned")
        queued_id = self.seed_vehicle("CTC-QUEUE100", "Queued", assigned=False)
        with server.connect() as db:
            server.execute(db, "UPDATE members SET available_today=0 WHERE id<>1")
            server.execute(db, "UPDATE vehicles SET location='CTC' WHERE id=?", (queued_id,))
            server.execute(db, "UPDATE members SET current_load=1,overall_load=1,auto_count=1 WHERE id=1")
        response = ResponseRecorder()

        server.Handler.complete_vehicle(response, active_id)

        self.assertEqual(response.status, 200)
        self.assertEqual(response.value["autoAssigned"], "CTC-QUEUE100")
        with server.connect() as db:
            queued = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (queued_id,)).fetchone()
            member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            self.assertEqual(queued["status"], "Assigned")
            self.assertEqual(queued["assigned_to"], 1)
            self.assertEqual(member["current_load"], 1)

    @patch("server.safe_notify_teams")
    def test_cancelling_upcoming_vehicle_does_not_send_teams_notification(self, notify):
        created = ResponseRecorder()
        server.Handler.create_upcoming_vehicle(created, {
            "vin": "UPCOMINGCANCEL", "program": "DT ICE", "location": "FREC", "comments": "",
        })
        response = ResponseRecorder()

        server.Handler.cancel_vehicle(response, created.value["id"], {"reason": "No longer expected"})

        self.assertEqual(response.status, 200)
        self.assertFalse(response.value["teamsSent"])
        notify.assert_not_called()
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (created.value["id"],)).fetchone()
            self.assertEqual(vehicle["status"], "Cancelled")

    @patch("server.notify_audit_teams", return_value=True)
    @patch("server.safe_notify_teams")
    def test_complete_can_send_only_to_audit_group(self, regular_notify, notify_audit):
        vehicle_id = self.seed_vehicle("AUDIT100", "Assigned")
        with server.connect() as db:
            server.execute(db, "UPDATE members SET current_load=1,overall_load=1,auto_count=1 WHERE id=1")
        response = ResponseRecorder()

        server.Handler.complete_vehicle(response, vehicle_id, {"sendForAudit": True, "spot": "12"})

        self.assertEqual(response.status, 200)
        self.assertTrue(response.value["auditSent"])
        notify_audit.assert_called_once()
        regular_notify.assert_not_called()
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            event = server.execute(db, "SELECT * FROM events WHERE vehicle_id=? AND event_type='Sent for Audit'", (vehicle_id,)).fetchone()
            self.assertEqual(vehicle["status"], "Completed")
            self.assertEqual(vehicle["audit_sent"], 1)
            self.assertEqual(vehicle["audit_spot"], "12")
            self.assertEqual(vehicle["completion_notice_status"], "Sent")
            self.assertEqual(vehicle["completion_notice_target"], "Audit")
            self.assertIsNotNone(event)

    @patch("server.safe_notify_teams", return_value=False)
    def test_failed_completion_notification_is_recorded_for_admin_retry(self, notify):
        vehicle_id = self.seed_vehicle("NOTICEFAIL100", "Assigned")
        with server.connect() as db:
            server.execute(db, "UPDATE members SET current_load=1 WHERE id=1")
        response = ResponseRecorder()

        server.Handler.complete_vehicle(response, vehicle_id)

        self.assertEqual(response.status, 200)
        self.assertFalse(response.value["teamsSent"])
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            self.assertEqual(vehicle["completion_notice_status"], "Failed")
            self.assertEqual(vehicle["completion_notice_target"], "Main")
            self.assertIn("did not accept", vehicle["completion_notice_error"])

    @patch("server.safe_notify_teams", return_value=True)
    def test_admin_can_retry_failed_completion_notification(self, notify):
        vehicle_id = self.seed_vehicle("NOTICERETRY100", "Completed")
        with server.connect() as db:
            server.execute(db, """
              UPDATE vehicles SET completion_notice_status='Failed',
                completion_notice_target='Main',completion_notice_error='Temporary failure'
              WHERE id=?
            """, (vehicle_id,))
        response = ResponseRecorder()

        server.Handler.retry_completion_notification(response, vehicle_id)

        self.assertEqual(response.status, 200)
        self.assertEqual(response.value["target"], "Main")
        notify.assert_called_once()
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            self.assertEqual(vehicle["completion_notice_status"], "Sent")
            self.assertIsNone(vehicle["completion_notice_error"])

    @patch("server.safe_notify_teams", return_value=True)
    def test_admin_can_resend_successful_recent_completion(self, notify):
        vehicle_id = self.seed_vehicle("NOTICERESEND100", "Completed")
        with server.connect() as db:
            server.execute(db, """
              UPDATE vehicles SET completion_notice_status='Sent',completion_notice_target='Main'
              WHERE id=?
            """, (vehicle_id,))
        response = ResponseRecorder()

        server.Handler.resend_completion_notification(response, vehicle_id)

        self.assertEqual(response.status, 200)
        self.assertEqual(response.value["target"], "Main")
        notify.assert_called_once()

    @patch("server.notify_audit_teams", return_value=True)
    def test_admin_resends_audit_completion_to_audit_group(self, notify_audit):
        vehicle_id = self.seed_vehicle("AUDITRESEND100", "Completed")
        with server.connect() as db:
            server.execute(db, """
              UPDATE vehicles SET completion_notice_status='Sent',
                completion_notice_target='Audit',audit_spot='18'
              WHERE id=?
            """, (vehicle_id,))
        response = ResponseRecorder()

        server.Handler.resend_completion_notification(response, vehicle_id)

        self.assertEqual(response.status, 200)
        self.assertEqual(response.value["target"], "Audit")
        notify_audit.assert_called_once()

    @patch("server.notify_audit_teams", return_value=True)
    def test_admin_can_choose_audit_when_resending_main_completion(self, notify_audit):
        vehicle_id = self.seed_vehicle("AUDITCHOICE100", "Completed")
        with server.connect() as db:
            server.execute(db, """
              UPDATE vehicles SET completion_notice_status='Sent',completion_notice_target='Main'
              WHERE id=?
            """, (vehicle_id,))
        response = ResponseRecorder()

        server.Handler.resend_completion_notification(
            response, vehicle_id, {"target": "Audit", "spot": "27"}
        )

        self.assertEqual(response.status, 200)
        self.assertEqual(response.value["target"], "Audit")
        notify_audit.assert_called_once()
        with server.connect() as db:
            vehicle = server.execute(db, "SELECT * FROM vehicles WHERE id=?", (vehicle_id,)).fetchone()
            event = server.execute(
                db, "SELECT * FROM events WHERE vehicle_id=? AND event_type='Sent for Audit'",
                (vehicle_id,),
            ).fetchone()
            self.assertEqual(vehicle["completion_notice_target"], "Audit")
            self.assertEqual(vehicle["audit_spot"], "27")
            self.assertEqual(vehicle["audit_sent"], 1)
            self.assertIsNotNone(event)

    def test_retirement_preserves_history_and_blocks_reactivation(self):
        vehicle_id = self.seed_vehicle("RETIRED-HISTORY", "Completed")
        server.init_db()
        response = ResponseRecorder()
        server.Handler.set_availability(response, 1, {"available": True})
        self.assertEqual(response.status, 409)
        with server.connect() as db:
            member = server.execute(db, "SELECT * FROM members WHERE id=1").fetchone()
            self.assertEqual(member["is_active"], 0)
            self.assertEqual(member["available_today"], 0)
            self.assertIsNotNone(server.execute(db, "SELECT id FROM events WHERE vehicle_id=? AND member_id=1", (vehicle_id,)).fetchone())
        queued = self.seed_vehicle("RETIRED-QUEUE", "Queued", assigned=False)
        response = ResponseRecorder()
        server.Handler.assign_vehicle(response, queued, {"assignMode": "Auto"})
        self.assertEqual(response.status, 200)
        self.assertNotEqual(response.value["assignedTo"], "Dheeraj Adabala")


    def test_queue_prefers_lowest_eligible_load_over_triggering_member(self):
        first = self.seed_vehicle("FAIR-QUEUE-1", "Queued", assigned=False)
        second = self.seed_vehicle("FAIR-QUEUE-2", "Queued", assigned=False)
        with server.connect() as db:
            server.execute(db, "UPDATE members SET available_today=0, current_load=0, overall_load=0")
            server.execute(db, "UPDATE members SET available_today=1, overall_load=6 WHERE id=10")
            server.execute(db, "UPDATE members SET available_today=1, overall_load=4 WHERE id=9")
            server.execute(db, "UPDATE members SET available_today=1, overall_load=5 WHERE id IN (2,5)")
            server.execute(db, "UPDATE members SET available_today=1, is_active=0 WHERE id=1")
            server.execute(db, "UPDATE members SET available_today=1, current_load=1 WHERE id=3")
            result = server.assign_oldest_waiting(db, 10)
            self.assertEqual(result[1]["id"], 9)
            self.assertEqual(result[0]["id"], first)
            self.assertEqual(server.execute(db, "SELECT assigned_to FROM vehicles WHERE id=?", (first,)).fetchone()["assigned_to"], 9)
            self.assertEqual(server.execute(db, "SELECT status FROM vehicles WHERE id=?", (second,)).fetchone()["status"], "Queued")
            self.assertEqual(server.execute(db, "SELECT overall_load FROM members WHERE id=9").fetchone()["overall_load"], 5)
            self.assertEqual(server.execute(db, "SELECT overall_load FROM members WHERE id=10").fetchone()["overall_load"], 6)
            result = server.assign_oldest_waiting(db, 10)
            self.assertEqual(result[1]["id"], 2)


if __name__ == "__main__":
    unittest.main()
