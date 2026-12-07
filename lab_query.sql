-- Upcoming SCHEDULED lab visits (tests booked as appointments with appointment_type = 'LAB').
-- Required output columns: visit_id, patient_id, hospital_id, start_at (timestamptz),
-- patient_name, test_name, send_to_phone. Optional: facility_name, facility_location.
-- :now is passed as %(now)s. Duplicates are handled by reminder_log, not here.
SELECT
    a.appointment_id::text AS visit_id,
    a.patient_id::text     AS patient_id,
    a.hospital_id,
    ((a.appointment_date + a.slot_time) AT TIME ZONE 'Asia/Kolkata') AS start_at,
    p.name                 AS patient_name,
    COALESCE((SELECT string_agg(li.investigation_name, ', ' ORDER BY li.investigation_name)
                FROM lab_appointment_items li
               WHERE li.appointment_id = a.appointment_id
                 AND li.status = 'SCHEDULED'), 'Lab test') AS test_name,
    COALESCE(c.centre_name, h.name)  AS facility_name,
    CASE WHEN a.collection_mode = 'HOME'
         THEN 'Home collection: ' || COALESCE(NULLIF(a.address, ''), 'your address')
         ELSE concat_ws(', ', NULLIF(c.address, ''), NULLIF(c.city, ''))
    END                    AS facility_location,
    COALESCE(NULLIF((SELECT string_agg(DISTINCT trim(inv.preparation_instructions), '; ')
                       FROM lab_appointment_items li
                       JOIN lab_investigations inv ON inv.investigation_id = li.investigation_id
                      WHERE li.appointment_id = a.appointment_id
                        AND li.status = 'SCHEDULED'
                        AND COALESCE(trim(inv.preparation_instructions), '') <> ''), ''),
             'No special preparation required') AS preparation_instructions,
    CASE WHEN p.relation_to_requester = 'self' THEN p.phone ELSE p.requested_by_phone END AS send_to_phone
FROM appointments a
JOIN patients p       ON p.patient_id  = a.patient_id
JOIN hospitals h      ON h.hospital_id = a.hospital_id
LEFT JOIN lab_centres c ON c.centre_id = a.centre_id
WHERE a.appointment_type = 'LAB'
  AND a.status = 'SCHEDULED'
  AND a.slot_time IS NOT NULL
  AND ((a.appointment_date + a.slot_time) AT TIME ZONE 'Asia/Kolkata') > %(now)s
ORDER BY start_at
