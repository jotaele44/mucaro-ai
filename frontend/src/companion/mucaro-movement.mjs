import {longMotion} from "./mucarito-interaction.mjs";
export {default as stageBackground} from "./mucaro-scene.webp";
export const frames = {
  "idle": [
    0,
    0
  ],
  "stepLeft": [
    1,
    0
  ],
  "stepRight": [
    2,
    0
  ],
  "blink": [
    3,
    0
  ],
  "flightUp": [
    4,
    0
  ],
  "flightDown": [
    5,
    0
  ],
  "wingRight": [
    0,
    1
  ],
  "wingLeft": [
    1,
    1
  ],
  "thinking": [
    2,
    1
  ],
  "laptop": [
    3,
    1
  ],
  "sleeping": [
    4,
    1
  ],
  "surprise": [
    5,
    1
  ],
  "leftContact": [
    0,
    2
  ],
  "leftPass": [
    1,
    2
  ],
  "rightContact": [
    2,
    2
  ],
  "rightPass": [
    3,
    2
  ],
  "leftUp": [
    4,
    2
  ],
  "leftDown": [
    5,
    2
  ],
  "rightUp": [
    0,
    3
  ],
  "rightDown": [
    1,
    3
  ],
  "alert": [
    2,
    3
  ],
  "joy": [
    3,
    3
  ],
  "concern": [
    4,
    3
  ],
  "reviewDown": [
    5,
    3
  ],
  "refNeutral": [
    0,
    4
  ],
  "refSide": [
    1,
    4
  ],
  "refWings": [
    2,
    4
  ],
  "refWave": [
    3,
    4
  ],
  "refPonder": [
    4,
    4
  ],
  "refLaptop": [
    5,
    4
  ],
  "refRest": [
    0,
    5
  ],
  "refProblem": [
    1,
    5
  ],
  "refCelebrate": [
    2,
    5
  ],
  "refAttention": [
    3,
    5
  ]
};
export const cell = {
  "columns": 6,
  "rows": 6
};
export const motions = {
  "mucaritoDance":longMotion("dance"),
  "mucaritoSleep":[["refRest",1000]],
  "mucaritoStretch":longMotion("stretch"),
  "mucaritoCurious":[["refSide",300],["blink",120],["refPonder",280],["refNeutral",150]],
  "mucaritoCelebrate":[["refCelebrate",390],["refWings",240],["refNeutral",320]],
  "mucaritoFlutter":[["refWings",225],["refSide",225],["refWings",225],["refNeutral",225]],
  "mucaritoPlayful":[["refCelebrate",210],["refWings",200],["refWave",200],["refWings",200],["refNeutral",270]],

  "idle": [
    [
      "refNeutral",
      3600
    ]
  ],
  "waiting": [
    [
      "refPonder",
      1400
    ],
    [
      "refNeutral",
      400
    ]
  ],
  "working": [
    [
      "refLaptop",
      2200
    ]
  ],
  "failed": [
    [
      "refProblem",
      2200
    ]
  ],
  "walkLeft": [
    [
      "leftContact",
      155
    ],
    [
      "leftPass",
      155
    ],
    [
      "stepLeft",
      155
    ]
  ],
  "walkRight": [
    [
      "rightContact",
      155
    ],
    [
      "rightPass",
      155
    ],
    [
      "stepRight",
      155
    ]
  ],
  "flightFront": [
    [
      "refWings",
      420
    ],
    [
      "refCelebrate",
      160
    ]
  ],
  "flightLeft": [
    [
      "leftUp",
      138
    ],
    [
      "leftDown",
      138
    ]
  ],
  "flightRight": [
    [
      "rightUp",
      138
    ],
    [
      "rightDown",
      138
    ]
  ],
  "waveLeft": [
    [
      "refWave",
      850
    ],
    [
      "refNeutral",
      270
    ]
  ],
  "waveRight": [
    [
      "refWave",
      850
    ],
    [
      "refNeutral",
      270
    ]
  ],
  "think": [
    [
      "refPonder",
      1600
    ]
  ],
  "review": [
    [
      "refPonder",
      1600
    ]
  ],
  "sleep": [
    [
      "refRest",
      2500
    ]
  ],
  "notify": [
    [
      "refAttention",
      2000.0
    ]
  ],
  "joy": [
    [
      "refCelebrate",
      2200
    ]
  ],
  "surprise": [
    [
      "refAttention",
      550
    ],
    [
      "refNeutral",
      900
    ]
  ],
  "referenceSide": [
    [
      "refSide",
      1200
    ]
  ]
};
export const bounds = {
  "idle": [
    47,
    28,
    209,
    236
  ],
  "stepLeft": [
    47,
    28,
    209,
    236
  ],
  "stepRight": [
    47,
    28,
    209,
    236
  ],
  "blink": [
    47,
    28,
    209,
    236
  ],
  "flightUp": [
    16,
    30,
    240,
    215
  ],
  "flightDown": [
    25,
    29,
    230,
    215
  ],
  "wingRight": [
    37,
    41,
    219,
    236
  ],
  "wingLeft": [
    38,
    42,
    217,
    236
  ],
  "thinking": [
    45,
    23,
    210,
    236
  ],
  "laptop": [
    41,
    31,
    215,
    236
  ],
  "sleeping": [
    30,
    68,
    226,
    236
  ],
  "surprise": [
    24,
    25,
    232,
    236
  ],
  "leftContact": [
    44,
    29,
    210,
    236
  ],
  "leftPass": [
    42,
    29,
    213,
    236
  ],
  "rightContact": [
    43,
    29,
    213,
    236
  ],
  "rightPass": [
    41,
    29,
    215,
    236
  ],
  "leftUp": [
    21,
    23,
    234,
    215
  ],
  "leftDown": [
    22,
    26,
    233,
    215
  ],
  "rightUp": [
    20,
    25,
    235,
    215
  ],
  "rightDown": [
    24,
    29,
    232,
    215
  ],
  "alert": [
    48,
    22,
    206,
    236
  ],
  "joy": [
    14,
    22,
    241,
    236
  ],
  "concern": [
    46,
    22,
    210,
    236
  ],
  "reviewDown": [
    46,
    25,
    210,
    236
  ],
  "refNeutral": [
    47,
    50,
    211,
    240
  ],
  "refSide": [
    35,
    48,
    225,
    240
  ],
  "refWings": [
    12,
    61,
    247,
    238
  ],
  "refWave": [
    38,
    47,
    229,
    240
  ],
  "refPonder": [
    47,
    49,
    204,
    239
  ],
  "refLaptop": [
    40,
    67,
    216,
    236
  ],
  "refRest": [
    31,
    83,
    232,
    238
  ],
  "refProblem": [
    51,
    33,
    227,
    239
  ],
  "refCelebrate": [
    13,
    53,
    244,
    239
  ],
  "refAttention": [
    47,
    43,
    215,
    236
  ]
};