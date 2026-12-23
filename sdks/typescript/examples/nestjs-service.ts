import { Injectable, OnModuleDestroy } from '@nestjs/common';
import OpenAI from 'openai';
import { UsageGateClient } from 'usagegate-sdk';
import { openai, type OpenAICalls } from 'usagegate-sdk/openai';

@Injectable()
export class ChatService implements OnModuleDestroy {
  private readonly ug = new UsageGateClient({
    serverUrl: process.env.USAGEGATE_URL!,
    apiKey: process.env.USAGEGATE_API_KEY!,
    spoolDir: process.env.USAGEGATE_SPOOL_DIR ?? '/var/lib/usagegate/spool',
    tags: { service: 'nestjs-example' },
  });
  private readonly provider = new OpenAI({ apiKey: process.env.OPENAI_API_KEY });
  private readonly calls: OpenAICalls = openai(this.ug);

  async complete(customerId: string, messages: Array<{ role: string; content: string }>) {
    const reply = await this.calls.chat(
      this.provider,
      { model: 'gpt-4o-mini', messages, max_tokens: 256 },
      { customer: customerId },
    );
    return reply.choices[0]?.message.content ?? '';
  }

  async onModuleDestroy(): Promise<void> {
    await this.ug.close();
  }
}
