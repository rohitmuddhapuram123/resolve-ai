// Landing-page illustration only. These entries are never sent to an API or used as case data.
interface IllustrativeEvent {
  id: string
  time: string
  title: string
  actor: string
  detail: string
}

export const illustrativeCase = {
  title: 'Delayed delivery',
  owner: 'Atlas',
  events: [
    {
      id: 'detection',
      time: '09:10',
      title: 'Missed delivery detected',
      actor: 'Shipment record',
      detail: 'The promised delivery window passed without a delivery scan, so Atlas opened a case before the shopper contacted support.',
    },
    {
      id: 'investigation',
      time: '09:16',
      title: 'Courier status checked',
      actor: 'Nexus',
      detail: 'Nexus checked the last courier scan and opened a simulated logistics ticket for the stalled parcel.',
    },
    {
      id: 'commitment',
      time: '09:22',
      title: 'Next update promised',
      actor: 'Sentinel',
      detail: 'Sentinel recorded who would follow up, what the shopper was promised, and when the update was due.',
    },
    {
      id: 'follow-up',
      time: '11:00',
      title: 'Shopper updated',
      actor: 'Sentinel',
      detail: 'The delivery scan was still missing at the deadline. Sentinel sent a status update in the example and kept the case open.',
    },
    {
      id: 'verification',
      time: '11:42',
      title: 'Delivery evidence verified',
      actor: 'Sentinel and Atlas',
      detail: 'Sentinel verified a new delivery scan in the shipment record. Atlas used that evidence to close the example case.',
    },
  ] satisfies IllustrativeEvent[],
  commitment: {
    action: 'Update the shopper on the delivery',
    dueAt: '11:00',
  },
}
