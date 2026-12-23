export type GitToolAction = 'status' | 'log';
export type DockerToolAction = 'containers' | 'images';
export type PostgresToolAction = 'overview' | 'tables';
export type WordPressToolAction = 'site_info' | 'list_posts';
export type TelegramBotToolAction = 'bot_info' | 'webhook_info';
export type ToolAction = GitToolAction | DockerToolAction | PostgresToolAction | WordPressToolAction | TelegramBotToolAction;

export type ToolExecutionResult = {
  tool_id: 'git' | 'docker' | 'postgres' | 'wordpress' | 'telegram_bot';
  action: ToolAction;
  project_id: string;
  workspace_id: string;
  status: 'ok' | 'error' | 'timeout';
  exit_code: number | null;
  stdout: string;
  stderr: string;
  truncated: boolean;
  started_at: string;
  finished_at: string;
};

