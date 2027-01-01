<?php
date_default_timezone_set('Asia/Manila');
header('Content-Type: application/json');

$host = "sql113.infinityfree.com";
$user = "if0_43470106";
$password = "i6lnIDKogPq";
$dbname = "if0_43470106_attendance_systems";

$conn = new mysqli($host, $user, $password, $dbname);
if ($conn->connect_error) {
    echo json_encode(["status" => "error", "message" => "Database connection failed"]);
    exit();
}
$conn->query("SET time_zone = '+08:00'");

$action = $_POST['action'] ?? '';

/* ------------------------------------------------------------------
   GET STUDENTS
------------------------------------------------------------------ */
if ($action == 'get_students') {
    // FIXED: include last_name + contact_number so Python can build "Last, First" names and send SMS
    $result = $conn->query("SELECT student_id, first_name, last_name, contact_number, face_image FROM students");
    $students = [];
    while ($row = $result->fetch_assoc()) {
        $students[] = $row;
    }
    echo json_encode(["status" => "success", "students" => $students]);
}

/* ------------------------------------------------------------------
   GET ATTENDANCE (for today) — used by Python to sync state
------------------------------------------------------------------ */
elseif ($action == 'get_attendance') {
    $date = $_POST['date'] ?? date('Y-m-d');

    $stmt = $conn->prepare(
        "SELECT id, student_id, status, session, time_in, time_out,
                CASE WHEN time_out IS NOT NULL AND time_out <> '0000-00-00 00:00:00'
                     THEN 1 ELSE 0 END AS completed
         FROM attendance
         WHERE DATE(time_in) = ? OR DATE(time_out) = ?
         ORDER BY id ASC"
    );
    $stmt->bind_param("ss", $date, $date);
    $stmt->execute();
    $res = $stmt->get_result();

    $attendance = [];
    while ($row = $res->fetch_assoc()) {
        $row['completed'] = (int)$row['completed'];
        $row['already_completed'] = ($row['completed'] === 1 || strtoupper((string)$row['status']) === 'ABSENT');
        $attendance[] = $row;
    }
    $stmt->close();

    echo json_encode(["status" => "success", "attendance" => $attendance]);
}

/* ------------------------------------------------------------------
   LOG ATTENDANCE  (handles TIME IN, TIME OUT, and ABSENT)
------------------------------------------------------------------ */
elseif ($action == 'log_attendance') {
    $student_id  = $_POST['student_id'] ?? '';
    $status      = strtoupper($_POST['status'] ?? 'PRESENT');
    $session_val = $_POST['session'] ?? ($_POST['session_val'] ?? 'SESSION_1');
    $client_time = trim($_POST['client_time'] ?? '');
    $parsed_client_ts = ($client_time !== '') ? strtotime($client_time) : false;
    $now_str     = ($parsed_client_ts !== false) ? date('Y-m-d H:i:s', $parsed_client_ts) : date('Y-m-d H:i:s');
    $target_date = substr($now_str, 0, 10);

    if ($student_id === '') {
        echo json_encode(["status" => "error", "message" => "Missing student_id"]);
        $conn->close();
        exit();
    }

    // Get first_name, last_name and contact_number automatically if not sent
    $sname = $_POST['sname'] ?? '';
    $contact_number = $_POST['contact_number'] ?? '';

    if (empty($sname) || empty($contact_number)) {
        $stmt_name = $conn->prepare(
            "SELECT first_name, last_name, contact_number FROM students WHERE student_id = ? LIMIT 1"
        );
        $stmt_name->bind_param("s", $student_id);
        $stmt_name->execute();
        $res_name = $stmt_name->get_result();
        if ($row_name = $res_name->fetch_assoc()) {
            if (empty($sname)) {
                $first_n = trim((string)($row_name['first_name'] ?? ''));
                $last_n  = trim((string)($row_name['last_name'] ?? ''));
                if ($last_n !== '' && $first_n !== '') {
                    $sname = $last_n . ", " . $first_n;   // "Last, First"
                } elseif ($last_n !== '') {
                    $sname = $last_n;
                } else {
                    $sname = $first_n;
                }
            }
            if (empty($contact_number)) {
                $contact_number = $row_name['contact_number'] ?? '';
            }
        }
        $stmt_name->close();
    }

    /* --------------------------------------------------------------
       ABSENT  ->  INSERT a new row with status = 'ABSENT'
    -------------------------------------------------------------- */
    if ($status === 'ABSENT') {
        // Prevent duplicate attendance/absent row for same student today
        $stmt_abs_chk = $conn->prepare(
            "SELECT id FROM attendance
             WHERE student_id = ?
               AND (DATE(time_in) = ? OR DATE(time_out) = ?)
             LIMIT 1"
        );
        $stmt_abs_chk->bind_param("sss", $student_id, $target_date, $target_date);
        $stmt_abs_chk->execute();
        $res_abs_chk = $stmt_abs_chk->get_result();

        if ($res_abs_chk->num_rows > 0) {
            $stmt_abs_chk->close();
            echo json_encode([
                "status"            => "success",
                "already_logged"    => true,
                "already_completed" => true,
                "completed"         => 1,
                "message"           => "Attendance already recorded today for $student_id"
            ]);
            $conn->close();
            exit();
        }
        $stmt_abs_chk->close();

        $stmt_abs = $conn->prepare(
            "INSERT INTO attendance (student_id, first_name, time_in, time_out, status, session)
             VALUES (?, ?, ?, ?, 'ABSENT', ?)"
        );
        $stmt_abs->bind_param("sssss", $student_id, $sname, $now_str, $now_str, $session_val);

        if ($stmt_abs->execute()) {
            echo json_encode([
                "status"            => "success",
                "completed"         => 1,
                "already_completed" => true,
                "message"           => "Marked ABSENT for $student_id"
            ]);
        } else {
            echo json_encode(["status" => "error", "message" => $stmt_abs->error]);
        }
        $stmt_abs->close();
    }

    /* --------------------------------------------------------------
       TIME OUT  ->  UPDATE the matching row created at time-in
    -------------------------------------------------------------- */
    elseif ($status === 'TIME_OUT' || strpos($status, 'OUT') !== false) {

        // Find the latest open row for this student today
        $stmt_find = $conn->prepare(
            "SELECT id FROM attendance
             WHERE student_id = ?
               AND DATE(time_in) = ?
               AND (time_out IS NULL OR time_out = '0000-00-00 00:00:00')
             ORDER BY id DESC
             LIMIT 1"
        );
        $stmt_find->bind_param("ss", $student_id, $target_date);
        $stmt_find->execute();
        $res_find = $stmt_find->get_result();

        if ($row = $res_find->fetch_assoc()) {
            $att_id = $row['id'];
            $stmt_find->close();

            // UPDATE the existing row with the time_out ONLY.
            // DO NOT change the status so it stays "PRESENT" or "LATE"
            $stmt_upd = $conn->prepare(
                "UPDATE attendance
                    SET time_out = ?
                  WHERE id = ?
                    AND (time_out IS NULL OR time_out = '0000-00-00 00:00:00')"
            );
            $stmt_upd->bind_param("si", $now_str, $att_id);

            if ($stmt_upd->execute() && $stmt_upd->affected_rows > 0) {
                echo json_encode([
                    "status"            => "success",
                    "completed"         => 1,
                    "already_completed" => false,
                    "message"           => "Time-out updated for $student_id"
                ]);
            } elseif ($stmt_upd->errno === 0) {
                echo json_encode([
                    "status"            => "success",
                    "completed"         => 1,
                    "already_logged"    => true,
                    "already_completed" => true,
                    "message"           => "Time-out already recorded for $student_id"
                ]);
            } else {
                echo json_encode(["status" => "error", "message" => $stmt_upd->error]);
            }
            $stmt_upd->close();
        } else {
            $stmt_find->close();

            // Check if a row already exists for today (completed time-out, ABSENT, or TIME_OUT)
            $stmt_exist = $conn->prepare(
                "SELECT id, time_out, status FROM attendance
                 WHERE student_id = ? AND (DATE(time_in) = ? OR DATE(time_out) = ?)
                 ORDER BY id DESC LIMIT 1"
            );
            $stmt_exist->bind_param("sss", $student_id, $target_date, $target_date);
            $stmt_exist->execute();
            $res_exist = $stmt_exist->get_result();

            if ($row_exist = $res_exist->fetch_assoc()) {
                $stmt_exist->close();
                echo json_encode([
                    "status"            => "success",
                    "completed"         => 1,
                    "already_logged"    => true,
                    "already_completed" => true,
                    "message"           => "Attendance for $student_id already completed today"
                ]);
            } else {
                $stmt_exist->close();

                // Fallback: No open row found, insert a new record
                $stmt = $conn->prepare(
                    "INSERT INTO attendance (student_id, first_name, time_in, time_out, status, session)
                     VALUES (?, ?, ?, ?, 'TIME_OUT', ?)"
                );
                $stmt->bind_param("sssss", $student_id, $sname, $now_str, $now_str, $session_val);

                if ($stmt->execute()) {
                    echo json_encode([
                        "status"            => "success",
                        "completed"         => 1,
                        "already_completed" => false,
                        "message"           => "Time-out (no prior time-in) logged for $student_id"
                    ]);
                } else {
                    echo json_encode(["status" => "error", "message" => $stmt->error]);
                }
                $stmt->close();
            }
        }
    }

    /* --------------------------------------------------------------
       TIME IN  ->  INSERT a new row with time_out = NULL
    -------------------------------------------------------------- */
    else {
        // Prevent duplicate time-in for same student today
        $stmt_chk = $conn->prepare(
            "SELECT id, time_out, status FROM attendance
             WHERE student_id = ? AND (DATE(time_in) = ? OR DATE(time_out) = ?)
             LIMIT 1"
        );
        $stmt_chk->bind_param("sss", $student_id, $target_date, $target_date);
        $stmt_chk->execute();
        $res_chk = $stmt_chk->get_result();

        if ($row_chk = $res_chk->fetch_assoc()) {
            $stmt_chk->close();
            $is_done = (!empty($row_chk['time_out']) && $row_chk['time_out'] !== '0000-00-00 00:00:00')
                || strtoupper((string)$row_chk['status']) === 'ABSENT';
            echo json_encode([
                "status"            => "error",
                "already_logged"    => true,
                "already_completed" => $is_done,
                "completed"         => $is_done ? 1 : 0,
                "message"           => "Already checked in today"
            ]);
            $conn->close();
            exit();
        }
        $stmt_chk->close();

        $stmt = $conn->prepare(
            "INSERT INTO attendance (student_id, first_name, time_in, status, session)
             VALUES (?, ?, ?, ?, ?)"
        );
        $stmt->bind_param("sssss", $student_id, $sname, $now_str, $status, $session_val);

        if ($stmt->execute()) {
            echo json_encode([
                "status"            => "success",
                "completed"         => 0,
                "already_completed" => false,
                "message"           => "Attendance logged successfully for $student_id"
            ]);
        } else {
            echo json_encode(["status" => "error", "message" => $stmt->error]);
        }
        $stmt->close();
    }
}

/* ------------------------------------------------------------------ */
else {
    echo json_encode(["status" => "error", "message" => "Invalid action"]);
}

$conn->close();
?>
