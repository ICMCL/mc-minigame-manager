export type ResourceState = 'preparing' | 'ready' | 'failed'
export type MapSourceType = 'uploaded' | 'generated'
export type ServerCore = 'paper' | 'fabric'
export type AddonSourceType = 'uploaded' | 'modrinth'
export type RecordingKind = 'player' | 'chunk'
export type RecordingFormat = 'flashback' | 'replay_mod'
export type RuntimeState =
  | 'preparing'
  | 'starting'
  | 'ready'
  | 'stopping'
  | 'backing_up'
  | 'stopped'
  | 'failed'
  | 'unknown'
export type TaskType = 'create_game' | 'delete_game' | 'start' | 'stop' | 'load_backup' | 'prepare_runtime'
export type TaskStatus = 'pending' | 'running' | 'succeeded' | 'failed' | 'canceled'
export type PortState = 'free' | 'reserved' | 'active' | 'releasing'

export interface Backup {
  backup_id: string
  reason: string
  clean_shutdown: boolean
  size_bytes: number
  sha256: string
  created_at: string
}

export interface ResourcePack {
  filename: string
  sha1: string
  sha256: string
  size_bytes: number
  pack_format: number
  required: boolean
  prompt: string | null
  url: string
}

export interface ServerSettings {
  spawn_protection?: number | null
  gamemode?: 'survival' | 'creative' | 'adventure' | 'spectator' | null
  difficulty?: 'peaceful' | 'easy' | 'normal' | 'hard' | null
  hardcore?: boolean | null
  pvp?: boolean | null
  allow_flight?: boolean | null
  max_players?: number | null
  white_list?: boolean | null
  view_distance?: number | null
  simulation_distance?: number | null
  level_seed?: string | null
  level_type?: string | null
  generate_structures?: boolean | null
  custom: Record<string, string>
}

export interface MapRecord {
  map_id: number
  state: ResourceState
  name: string
  source_type: MapSourceType
  mc_version: string
  data_version: number | null
  paper_build: string
  java_major: number
  created_at: string
  resource_pack: ResourcePack | null
  server_settings: ServerSettings
  description?: string | null
  has_icon?: boolean
}

export interface UpdateMapInput {
  name?: string
  description?: string | null
  server_settings?: ServerSettings
  resource_pack_required?: boolean
  resource_pack_prompt?: string | null
}

export interface RecordingChunkArea {
  name: string
  dimension: string
  from_x: number
  from_z: number
  to_x: number
  to_z: number
}

export interface GameAddonConfig {
  managed_addons: string[]
  custom_addon_ids: number[]
  voice_enabled: boolean
  voice_broadcast_range: number
  recording_enabled: boolean
  recording_chunks: RecordingChunkArea[]
  memory_override: string | null
}

export interface Game {
  game_id: number
  map_id: number
  map_name: string
  mc_version: string
  paper_build: string
  java_major: number
  server_core: ServerCore
  state: ResourceState
  name: string
  created_at: string
  last_played_at: string | null
  runtime_state: RuntimeState | null
  port: number | null
  public_address: string | null
  backups: Backup[]
  recording_count: number
  server_settings: ServerSettings & { connection_throttle?: number | null }
  addon_config: GameAddonConfig
}

export interface CreateGameOptions {
  serverCore?: ServerCore
  addonConfig?: GameAddonConfig
  autoStart?: boolean
  port?: number
}

export interface UpdateGameInput {
  name?: string
  server_settings?: ServerSettings & { connection_throttle?: number | null }
  addon_config?: GameAddonConfig
}

export interface GameLogs {
  game_id: number
  lines: string[]
  available: boolean
  truncated: boolean
}

export interface Task {
  task_id: string
  type: TaskType
  status: TaskStatus
  step: string
  map_id: number | null
  game_id: number | null
  backup_id: string | null
  requested_port: number | null
  progress: number
  result: Record<string, unknown> | null
  error_code: string | null
  error_message: string | null
  created_at: string
  updated_at: string
  finished_at: string | null
}

export interface RunningGame {
  game_id: number
  game_name: string
  mc_version: string
  server_core?: ServerCore
  voice_enabled?: boolean
  recording_enabled?: boolean
  last_played_at: string | null
  observed_state: RuntimeState
  port: number
  public_address: string | null
  last_error: string | null
}

export interface Port {
  port: number
  state: PortState
  game_id: number | null
}

export interface Status {
  running_games: RunningGame[]
  tasks: Task[]
  ports: Port[]
}

export interface ApiErrorBody {
  error?: {
    code: string
    message: string
    details: Record<string, unknown>
  }
}

export interface TaskAccepted {
  task_id: string
  game_id?: number | null
  status: TaskStatus
  map_id?: number
  port?: number
  backup_id?: string
}

export interface MapUploadFiles {
  mapFile: File
  paperBuild?: string
  resourcePack?: File
  resourcePackRequired?: boolean
  resourcePackPrompt?: string
  paperUrl?: string
  paperSha256?: string
  signal?: AbortSignal
}

export interface MapUploadInput extends MapUploadFiles {
  name: string
  description?: string
  serverSettings?: ServerSettings
}

export interface MapReplaceInput extends MapUploadFiles {
  keepResourcePack?: boolean
}

export interface GenerateMapInput {
  name: string
  description?: string
  mc_version: string
  paper_build?: string
  paper_url?: string
  paper_sha256?: string
  server_settings: ServerSettings
}

export interface PaperVersion {
  version: string
  java_major: number
}

export interface CoreVersion {
  version: string
  java_major: number
  paper_supported: boolean
  fabric_supported: boolean
}

export interface ManagedAddonCatalogItem {
  key: string
  name: string
  description: string
  category: 'optimization' | 'recording' | 'voice' | 'utility'
  supported_cores: ServerCore[]
  default_enabled: boolean
  recommended: boolean
  requires_client_mod: boolean
  available: boolean
  bundled_by_core: boolean
  reason: string | null
  modrinth_project_id: string | null
}

export interface AddonRecord {
  addon_id: number
  name: string
  slug: string
  source_type: AddonSourceType
  supported_cores: ServerCore[]
  modrinth_project_id: string | null
  version: string | null
  mc_versions: string[]
  sha256: string | null
  filename: string | null
  size_bytes: number | null
  requires_client_mod: boolean
  default_enabled: boolean
  extra_metadata: Record<string, unknown>
  created_at: string
}

export interface ModrinthSearchHit {
  project_id: string
  slug: string
  title: string
  description: string
  author: string
  icon_url: string | null
  downloads: number
  supported_cores: ServerCore[]
  requires_client_mod: boolean
  already_managed: boolean
  already_imported_id: number | null
}

export interface RecordingItem {
  recording_id: number
  game_id: number
  run_id: string | null
  kind: RecordingKind
  format: RecordingFormat
  target_name: string
  player_uuid: string | null
  mc_version: string
  voice_recorded: boolean
  duration_ms: number | null
  size_bytes: number
  sha256: string
  filename: string
  clean_shutdown: boolean
  created_at: string
}

export interface RecordingRunGroup {
  run_id: string
  bundle_available: boolean
  created_at: string
  clean_shutdown: boolean
  voice_recorded: boolean
  total_size_bytes: number
  recordings: RecordingItem[]
}

export interface DownloadTicket {
  url: string
  expires_at: string
}

export interface RuntimeImageStatus {
  java_major: number
  image: string
  present: boolean
}

export interface CachedArtifact {
  kind: 'paper' | 'fabric' | 'modrinth'
  filename: string
  size_bytes: number
  label: string
  version: string | null
}

export interface RuntimeOverview {
  backend: string
  worker_updated_at: string | null
  container_memory: string
  recording_container_memory: string
  max_container_memory: string
  images: RuntimeImageStatus[]
  cached_artifacts: CachedArtifact[]
  cached_total_bytes: number
}

export interface ChunkedUploadCreated {
  upload_id: string
  chunk_size: number
  completed: boolean
}

export interface MapUploadResult {
  map_id: number
  name: string
  mc_version: string
}
